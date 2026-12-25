"""The owner's chat search as it was before it stopped at a full page: the oracle's truth.

Copied from ``app/db/sessions.py`` at 5949872f4 and frozen: it shares no query with
the search it judges. Do not repair or tidy it. Only what decides which text of a
message a person can see (``sql_search_visible_text``) is the product's own.
"""
import json
from typing import Any, List, Optional

from app.db.base import get_cursor, get_db, rows_to_list
from app.db.compat import ph, sql_ilike


def _share_sessions_across_installs():
    from app.db import sessions
    return sessions._share_sessions_across_installs()


def _instance_filter(_ph: str, col_prefix: str = "") -> tuple[str, list]:
    if _share_sessions_across_installs():
        return "", []
    from app.core.config import settings
    return (
        f" AND ({col_prefix}instance_id = {_ph} OR {col_prefix}instance_id IS NULL)",
        [settings.effective_instance_id],
    )


def _fts_query_term(query: str) -> str:
    cleaned = query.strip()
    if not cleaned:
        return ""
    return cleaned


def _search_literal_pattern(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _search_without_jit(cursor) -> None:
    cursor.execute("SELECT set_config('jit', 'off', true) AS jit")


def _store_search_ctes(
    projection: str, placeholder: str, entry_source: str, fts_source: str, instance_sql: str,
) -> str:
    from app.core.harness_reminders import sql_search_visible_text
    entry_content = "sse.entry #> '{message,content}'"
    visible = f"""CASE
                WHEN sse.entry->>'type' IS DISTINCT FROM 'user' THEN sse_entry_text(sse.entry)
                WHEN jsonb_typeof({entry_content}) = 'string'
                    THEN {sql_search_visible_text("sse.entry #>> '{message,content}'")}
                ELSE (SELECT string_agg({sql_search_visible_text("block ->> 'text'")}, ' ')
                      FROM jsonb_array_elements(
                          CASE WHEN jsonb_typeof({entry_content}) = 'array'
                          THEN {entry_content} ELSE '[]'::jsonb END) AS block
                      WHERE block ->> 'type' = 'text')
            END"""
    return f"""
        store_hits AS (
            SELECT DISTINCT ON (c.session_pk) c.session_pk, c.visible, c.created_at
            FROM (
                SELECT s.id AS session_pk, sse.created_at, {visible} AS visible
                FROM {entry_source}
                INNER JOIN sessions s ON s.sdk_session_id = sse.session_id
                WHERE sse.subpath IS NULL
                AND (sse.id IN (SELECT e.id FROM {fts_source}
                        WHERE e.subpath IS NULL
                        AND to_tsvector('english', sse_entry_text(e.entry)) @@ plainto_tsquery('english', {placeholder}))
                     OR sse_entry_text(sse.entry) ILIKE {placeholder})
                AND COALESCE(s.status, 'active') <> 'failed'{instance_sql}
                ORDER BY s.id
                OFFSET 0
            ) c
            WHERE c.visible ILIKE {placeholder}
                OR to_tsvector('english', c.visible) @@ plainto_tsquery('english', {placeholder})
            ORDER BY c.session_pk, c.created_at DESC
        ),
        store_matches AS (
            SELECT
                {projection},
                'content' as match_type,
                ts_headline('english', h.visible, plainto_tsquery('english', {placeholder}),
                    'MaxFragments=1,MaxWords=20,MinWords=5') as match_snippet,
                h.created_at as match_time
            FROM store_hits h
            INNER JOIN sessions s ON s.id = h.session_pk
        ),"""


def _native_search_cte(
    projection: str, placeholder: str, instance_sql: str, cursor: Any, query: str,
) -> tuple[str, str]:
    from app.core.harness_reminders import sql_search_visible_text
    from app.db import session_recall
    from app.db.history_indexing import search_table
    native_source = search_table(cursor, "fluid_session_nodes", "n")
    if session_recall.native_search_ready(cursor):
        recall_source = search_table(cursor, session_recall.TABLE, "r")
        prefilter = f"""(n.session_id, n.node_id) IN (
            SELECT r.session_id, r.row_key FROM {recall_source}
            WHERE r.source = 'n' AND r.part >= 0 AND r.body ILIKE {placeholder}
            UNION ALL
            SELECT r.session_id, r.row_key FROM {recall_source}
            WHERE r.source = 'n' AND r.part = {session_recall.PENDING}
            UNION ALL
            SELECT r.session_id, r.row_key FROM {recall_source}
            WHERE r.source = 'n' AND r.part >= {session_recall.NATIVE_CAPPED_PART}
        )"""
        pattern = _search_literal_pattern(query.split()[0][:session_recall.CHUNK_OVERLAP + 1])
    else:
        # Correct degraded mode on old/partial installs or without pg_trgm.
        prefilter = f"n.message::text ILIKE {placeholder}"
        pattern = _search_literal_pattern(json.dumps(query.split()[0], ensure_ascii=False)[1:-1])
    native_content = ("CASE WHEN jsonb_typeof(n.message->'content') = 'array' "
                      "THEN n.message->'content' ELSE '[]'::jsonb END")
    return f"""
        native_matches AS (
            SELECT DISTINCT ON (s.id)
                {projection},
                'content' as match_type,
                substring(texts.content FROM greatest(1, strpos(lower(texts.content), lower({placeholder})) - 60)
                    FOR 240) as match_snippet,
                to_timestamp(n.ts) as match_time
            FROM {native_source}
            INNER JOIN sessions s ON s.sdk_session_id = n.session_id
            CROSS JOIN LATERAL (
                SELECT string_agg(block->>'text', ' ' ORDER BY ord) AS spaced,
                    string_agg(block->>'text', '' ORDER BY ord) AS joined
                FROM jsonb_array_elements({native_content}) WITH ORDINALITY AS blocks(block, ord)
                WHERE block->>'kind' = 'text'
            ) raw
            CROSS JOIN LATERAL (
                SELECT CASE
                    WHEN n.message->>'role' IS DISTINCT FROM 'user' THEN raw.spaced
                    WHEN jsonb_typeof(n.message->'submitted_prompt') = 'number'
                        AND (n.message->>'submitted_prompt')::numeric
                            BETWEEN 0 AND length(COALESCE(raw.joined, ''))
                        THEN left(COALESCE(raw.joined, ''), (n.message->>'submitted_prompt')::int)
                    ELSE (SELECT string_agg({sql_search_visible_text("block->>'text'")}, ' ' ORDER BY ord)
                          FROM jsonb_array_elements({native_content}) WITH ORDINALITY AS blocks(block, ord)
                          WHERE block->>'kind' = 'text')
                END AS content
                OFFSET 0
            ) texts
            WHERE {prefilter}
            AND texts.content ILIKE {placeholder}
            AND n.message->>'role' IN ('user', 'assistant')
            AND COALESCE(s.status, 'active') <> 'failed'{instance_sql}
            ORDER BY s.id, n.ts DESC
        ),
    """, pattern


def search_sessions_paginated(
    query: str,
    project_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    api_user_id: Optional[str] = None,
    admin_only: bool = False,
    limit: int = 20,
    offset: int = 0
) -> tuple[List[Any], int]:
    if not query or not query.strip():
        return [], 0

    literal_pattern = _search_literal_pattern(query.strip())
    search_term = literal_pattern
    fts_query = _fts_query_term(query)
    _ph = ph()
    # Cross-install sharing (default): no per-install clause. Isolation mode:
    # restrict both CTEs to this install (legacy NULL rows visible everywhere).
    inst_sql, inst_params = _instance_filter(_ph, "s.")
    inst_sql += " AND COALESCE(s.hidden, FALSE) = FALSE AND COALESCE(s.is_worker, FALSE) = FALSE"

    with get_db() as conn:
        cursor = get_cursor(conn)
        from app.db.history_indexing import search_table
        message_source = search_table(cursor, "session_messages", "sm")
        entry_source = search_table(cursor, "session_store_entries", "sse")

        # Build the base CTE using Postgres tsvector FTS.
        # Uses DISTINCT ON (id) to deduplicate sessions, preferring title
        # matches over content matches. store_matches searches the JSONB
        # transcript mirror (session_store_entries) via the IMMUTABLE
        # sse_entry_text() + idx_sse_fts GIN index — under postgres_only the
        # assistant/tool history lives there, not in session_messages. Joined to
        # sessions on sdk_session_id. match_count = COUNT(*) OVER (PARTITION BY
        # id) taken BEFORE the final dedupe, i.e. how many of {title,
        # legacy-content, store-content} hit.
        native_cte, native_pattern = _native_search_cte("s.*", _ph, inst_sql, cursor, query)
        base_cte = f"""
        WITH title_matches AS (
            SELECT
                s.*,
                'title' as match_type,
                s.title as match_snippet,
                s.updated_at as match_time
            FROM sessions s
            WHERE {sql_ilike('s.title')}
            AND COALESCE(s.status, 'active') <> 'failed'{inst_sql}
        ),
        content_matches AS (
            SELECT DISTINCT ON (s.id)
                s.*,
                'content' as match_type,
                ts_headline('english', sm.content, plainto_tsquery('english', {_ph}),
                    'MaxFragments=1,MaxWords=20,MinWords=5') as match_snippet,
                sm.created_at as match_time
            FROM {message_source}
            INNER JOIN sessions s ON s.id = sm.session_id
            WHERE (sm.content_tsv @@ plainto_tsquery('english', {_ph}) OR sm.content ILIKE {_ph})
            AND sm.role IN ('user', 'assistant')
            AND COALESCE(s.status, 'active') <> 'failed'{inst_sql}
            ORDER BY s.id, sm.created_at DESC
        ),
        {_store_search_ctes("s.*", _ph, entry_source,
                            search_table(cursor, "session_store_entries", "e"), inst_sql)}
        {native_cte}
        all_matches AS (
            SELECT *, COUNT(*) OVER (PARTITION BY id) as match_count
            FROM (
                SELECT * FROM title_matches
                UNION ALL
                SELECT * FROM content_matches
                UNION ALL
                SELECT * FROM store_matches
                UNION ALL
                SELECT * FROM native_matches
            ) unioned
        ),
        deduped_matches AS (
            SELECT DISTINCT ON (id) *
            FROM all_matches
            WHERE 1=1
        """
        # Param order follows CTE order: title ILIKE needs search_term (+
        # instance_id when isolated); content ts_headline + WHERE @@ each need
        # fts_query (+ instance_id); store follows _store_search_ctes.
        base_params: List[Any] = [
            search_term, *inst_params,
            fts_query, fts_query, literal_pattern, *inst_params,
            fts_query, literal_pattern, *inst_params, literal_pattern, fts_query, fts_query,
            query.strip(), native_pattern, literal_pattern, *inst_params,
        ]

        # Build filter conditions
        filter_sql = ""
        filter_params: List[Any] = []

        if project_id:
            filter_sql += f" AND project_id = {_ph}"
            filter_params.append(project_id)
        if profile_id:
            filter_sql += f" AND profile_id = {_ph}"
            filter_params.append(profile_id)
        if admin_only:
            filter_sql += " AND api_user_id IS NULL"
        elif api_user_id:
            filter_sql += f" AND api_user_id = {_ph}"
            filter_params.append(api_user_id)

        # Count query - count unique deduplicated sessions
        count_sql = base_cte + filter_sql + """
            ORDER BY id, CASE WHEN match_type = 'title' THEN 0 ELSE 1 END
        )
        SELECT COUNT(*) as cnt FROM deduped_matches
        """
        _search_without_jit(cursor)
        cursor.execute(count_sql, base_params + filter_params)
        row = cursor.fetchone()
        total = row["cnt"]

        # Data query with pagination
        data_sql = base_cte + filter_sql + f"""
            ORDER BY id, CASE WHEN match_type = 'title' THEN 0 ELSE 1 END
        )
        SELECT * FROM deduped_matches
        ORDER BY
            CASE WHEN match_type = 'title' THEN 0 ELSE 1 END,
            updated_at DESC, id DESC
        LIMIT {_ph} OFFSET {_ph}
        """
        cursor.execute(data_sql, base_params + filter_params + [limit, offset])
        results = rows_to_list(cursor.fetchall())

        return results, total
