"""SQL views joining facts to the flag log (ADR 0003 section 4). Computed, never stored.

Timestamps are all ``utc_iso`` form, so string order is time order, and a point 60 s or 120 s
later is the whole-second part moved and the fraction kept as text (SQLite's date functions
round to milliseconds, which would carry 59.9999995 into the next second). ``coverage`` mirrors
``flagstate.coverage``; the ``client_*`` columns mirror ``flagstate.client_coverage`` (ADR 0006).
"""

from .writers import ENTRYPOINT_KINDS

_VIEWS = (
    "flag_passes",
    "requests_flagged",
    "session_base",
    "session_metrics",
    "session_model_metrics",
)


def _later(ts: str, seconds: int) -> str:
    whole = f"strftime('%Y-%m-%dT%H:%M:%S', substr({ts}, 1, 19), '+{seconds} seconds')"
    return f"({whole} || substr({ts}, 20))"


def _observed_until(run: str) -> str:
    """A run is trusted to its last heartbeat; only the latest run gets the 120 s grace, since a
    later run proves the earlier one ended and unknown time must not count as observed."""
    return f"""CASE WHEN EXISTS (
            SELECT 1 FROM collector_runs n WHERE n.started_at > {run}.started_at)
        THEN {run}.alive_at ELSE {_later(f"{run}.alive_at", 120)} END"""


def _coverage(t: str) -> str:
    return f"""CASE
        WHEN NOT EXISTS (SELECT 1 FROM collector_runs)
             OR {t} < (SELECT MIN(started_at) FROM collector_runs) THEN 'before_log'
        WHEN EXISTS (SELECT 1 FROM collector_runs c
                     WHERE c.started_at <= {t} AND {t} <= {_observed_until("c")})
             THEN 'observed'
        ELSE COALESCE(
            (SELECT CASE WHEN c.startup_flag_events = 0 THEN 'gap_quiet' ELSE 'gap_changed' END
             FROM collector_runs c WHERE c.started_at > {t} ORDER BY c.started_at LIMIT 1),
            'down')
    END"""


def _watermark(coverage: str, t: str) -> str:
    return f"""CASE WHEN {coverage} IN ('observed', 'gap_quiet')
        THEN COALESCE((SELECT e.id FROM events e WHERE e.source = 'flags' AND e.ts <= {t}
                       ORDER BY e.ts DESC, e.id DESC LIMIT 1), 0)
    END"""


def _kind_of(entrypoint: str) -> str:
    """``sessions.entrypoint`` to a client kind, from the one table the writer rebuild uses."""
    arms = " ".join(f"WHEN '{e}' THEN '{k}'" for e, k in ENTRYPOINT_KINDS.items())
    return f"CASE {entrypoint} {arms} END"


def _profile_pass(t: str, kind: str, version: str) -> str:
    """ts of the newest assigned pass of ``(kind, version)`` at or before ``t``, else NULL."""
    return f"""CASE WHEN {kind} IS NOT NULL AND {version} IS NOT NULL THEN (
        SELECT w.ts FROM flag_writers w WHERE w.kind = {kind} AND w.version = {version}
        AND w.status = 'assigned' AND w.ts <= {t} ORDER BY w.ts DESC LIMIT 1) END"""


def _client_coverage(t: str, kind: str, version: str, cache: str, pass_ts: str) -> str:
    """ADR 0006 section 3, rules 1 to 7 in order. ``pass_ts`` is ``_profile_pass`` of the same
    arguments, as a column of the enclosing select."""
    return f"""CASE
        WHEN {kind} IS NULL OR {version} IS NULL THEN 'unmapped'
        WHEN {cache} NOT IN ('observed', 'gap_quiet') THEN {cache}
        WHEN NOT EXISTS (SELECT 1 FROM flag_writers)
             OR (SELECT MIN(e.ts) FROM events e WHERE e.source = 'flags'
                 AND e.id > (SELECT MAX(watermark) FROM flag_writers)) <= {t} THEN 'pending'
        WHEN {pass_ts} IS NULL THEN 'no_state'
        WHEN EXISTS (SELECT 1 FROM flag_writers a WHERE a.ts > {pass_ts} AND a.ts <= {t}
                     AND (a.status = 'ambiguous_kind'
                          OR (a.status = 'ambiguous_version' AND a.kind = {kind})))
             THEN 'ambiguous'
        WHEN EXISTS (SELECT 1 FROM collector_runs c WHERE c.started_at > {pass_ts}
                     AND c.started_at <= {t}
                     AND (c.startup_flag_events IS NULL OR c.startup_flag_events <> 0))
             THEN 'gap_changed'
        ELSE {cache}
    END"""


def _client_column(column: str, coverage: str, pass_ts: str) -> str:
    return f"""CASE WHEN {coverage} IN ('observed', 'gap_quiet')
        THEN (SELECT w.{column} FROM flag_writers w WHERE w.ts = {pass_ts}) END"""


_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
           "thinking_tokens")  # fmt: skip


def _sum(column: str, where: str = "1") -> str:
    return f"SUM(CASE WHEN {where} THEN {column} END)"


def _marks(kind: str) -> str:
    return f"COALESCE(SUM(kind = '{kind}'), 0)"


def _switches(column: str) -> str:
    return f"""(SELECT COUNT(*) FROM (
        SELECT {column} AS cur, LAG({column}) OVER (ORDER BY ts) AS prev
        FROM requests WHERE session_id = b.session_id AND agent_id IS NULL)
        WHERE prev IS NOT NULL AND cur IS NOT NULL AND prev <> cur)"""


def _first_main(column: str) -> str:
    return f"""(SELECT {column} FROM requests q
        WHERE q.session_id = b.session_id AND q.agent_id IS NULL ORDER BY q.ts LIMIT 1)"""


def _distinct_in_order(column: str) -> str:
    return f"""(SELECT group_concat({column}) FROM (
        SELECT {column} FROM requests q WHERE q.session_id = b.session_id AND {column} IS NOT NULL
        GROUP BY {column} ORDER BY MIN(q.ts)))"""


def statements() -> tuple[str, ...]:
    drops = tuple(f"DROP VIEW IF EXISTS {name}" for name in reversed(_VIEWS))
    token_cols = ",\n        ".join(f"{_sum(c)} AS {c}" for c in _TOKENS)
    token_cols_main = ",\n        ".join(
        f"COALESCE({_sum(c, 'agent_id IS NULL')}, 0) AS {c}_main,"
        f" COALESCE({_sum(c, 'agent_id IS NOT NULL')}, 0) AS {c}_sub"
        for c in _TOKENS
    )
    flag_passes = """CREATE VIEW flag_passes AS
        SELECT ts, MAX(id) AS watermark, COUNT(*) AS changes
        FROM events WHERE source = 'flags' GROUP BY ts"""
    # The cache-level coverage is the costly part (a scan of the runs per row), and SQLite would
    # otherwise copy its expression into every column that mentions it. MATERIALIZED (SQLite
    # 3.35) computes it once per row.
    requests_flagged = f"""CREATE VIEW requests_flagged AS
        WITH a AS MATERIALIZED (
            SELECT r.*, {_kind_of("s.entrypoint")} AS client_kind,
                   {_coverage("r.ts")} AS coverage
            FROM requests r LEFT JOIN sessions s ON s.session_id = r.session_id)
        SELECT c.*,
               {_client_column("watermark", "c.client_coverage", "c.client_pass_ts")}
                   AS client_wm,
               {_client_column("state_ts", "c.client_coverage", "c.client_pass_ts")}
                   AS client_state_ts
        FROM (SELECT b.*,
                     {
        _client_coverage("b.ts", "b.client_kind", "b.cc_version", "b.coverage", "b.client_pass_ts")
    } AS client_coverage
              FROM (SELECT a.*, {_watermark("a.coverage", "a.ts")} AS flags_wm,
                           {_profile_pass("a.ts", "a.client_kind", "a.cc_version")}
                               AS client_pass_ts
                    FROM a) b) c"""
    session_base = f"""CREATE VIEW session_base AS
        SELECT b.session_id, s.project, s.entrypoint, s.derived_from, s.derived_via,
               s.cost_usd, s.lines_added, s.lines_removed,
               b.start_ts, b.end_ts, {_later("b.start_ts", 60)} AS settled_ts,
               {_first_main("model")} AS model, {_distinct_in_order("model")} AS models,
               {_switches("model")} AS model_switches,
               {_first_main("effort")} AS effort, {_distinct_in_order("effort")} AS efforts,
               {_switches("effort")} AS effort_switches,
               COALESCE(r.requests_main, 0) AS requests_main,
               COALESCE(r.requests_sub, 0) AS requests_sub,
               COALESCE(r.subagents, 0) AS subagents,
               r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_write_tokens,
               r.thinking_tokens, r.thinking_ms, r.refusal_requests,
               {", ".join(f"r.{c}_main, r.{c}_sub" for c in _TOKENS)},
               COALESCE(m.prompts, 0) AS prompts, COALESCE(m.notifications, 0) AS notifications,
               COALESCE(m.commands, 0) AS commands, COALESCE(m.injected, 0) AS injected,
               COALESCE(m.compactions, 0) AS compactions,
               COALESCE(m.api_errors, 0) AS api_errors, COALESCE(m.api_retries, 0) AS api_retries,
               COALESCE(m.refusal_fallbacks, 0) AS refusal_fallbacks,
               COALESCE(m.refusal_no_fallbacks, 0) AS refusal_no_fallbacks,
               COALESCE(t.tool_calls, 0) AS tool_calls, COALESCE(t.tool_errors, 0) AS tool_errors
        FROM (SELECT session_id, MIN(ts) AS start_ts, MAX(ts) AS end_ts FROM (
                  SELECT session_id, ts FROM requests UNION ALL SELECT session_id, ts FROM marks)
              GROUP BY session_id) b
        LEFT JOIN sessions s ON s.session_id = b.session_id
        LEFT JOIN (
            SELECT session_id,
                   COALESCE(SUM(agent_id IS NULL), 0) AS requests_main,
                   COALESCE(SUM(agent_id IS NOT NULL), 0) AS requests_sub,
                   COUNT(DISTINCT agent_id) AS subagents,
                   {token_cols},
                   {_sum("thinking_ms")} AS thinking_ms,
                   COALESCE(SUM(stop_reason = 'refusal'), 0) AS refusal_requests,
                   {token_cols_main}
            FROM requests GROUP BY session_id) r ON r.session_id = b.session_id
        LEFT JOIN (
            SELECT session_id, {_marks("prompt")} AS prompts,
                   {_marks("notification")} AS notifications, {_marks("command")} AS commands,
                   {_marks("injected")} AS injected, {_marks("compaction")} AS compactions,
                   {_marks("api_error")} AS api_errors, {_marks("api_retry")} AS api_retries,
                   {_marks("refusal_fallback")} AS refusal_fallbacks,
                   {_marks("refusal_no_fallback")} AS refusal_no_fallbacks
            FROM marks GROUP BY session_id) m ON m.session_id = b.session_id
        LEFT JOIN (
            SELECT tc.session_id, COUNT(*) AS tool_calls,
                   COALESCE(SUM(tr.is_error = 1), 0) AS tool_errors
            FROM tool_calls tc LEFT JOIN tool_results tr ON tr.tool_use_id = tc.tool_use_id
            GROUP BY tc.session_id) t ON t.session_id = b.session_id"""
    # flag_passes_during reads events, not flag_passes: SQLite does not push the session's time
    # range into that view's GROUP BY, so it regrouped the whole log once per session (#31).
    session_metrics = f"""CREATE VIEW session_metrics AS
        WITH z AS MATERIALIZED (
            SELECT g.*, {_kind_of("g.entrypoint")} AS client_kind,
                   (SELECT q.cc_version FROM requests q
                    WHERE q.session_id = g.session_id ORDER BY q.ts LIMIT 1)
                       AS client_version,
                   {_coverage("g.start_ts")} AS coverage_start,
                   {_coverage("g.settled_ts")} AS coverage_settled
            FROM session_base g)
        SELECT y.*,
               {_watermark("y.coverage_start", "y.start_ts")} AS flags_wm_start,
               {_watermark("y.coverage_settled", "y.settled_ts")} AS flags_wm_settled,
               (SELECT COUNT(DISTINCT e.ts) FROM events e
                WHERE e.source = 'flags' AND e.ts > y.start_ts AND e.ts <= y.end_ts)
                   AS flag_passes_during,
               {_client_column("watermark", "y.client_coverage_start", "y.client_pass_start")}
                   AS client_wm_start,
               {_client_column("state_ts", "y.client_coverage_start", "y.client_pass_start")}
                   AS client_state_start,
               {_client_column("watermark", "y.client_coverage_settled", "y.client_pass_settled")}
                   AS client_wm_settled,
               CASE WHEN y.client_coverage_start NOT IN ('unmapped', 'pending') THEN (
                   SELECT COUNT(DISTINCT f.ts) FROM client_flag_changes f
                   WHERE f.kind = y.client_kind AND f.version = y.client_version
                   AND f.status = 'server' AND f.ts > y.start_ts AND f.ts <= y.end_ts) END
                   AS client_changes_during
        FROM (SELECT x.*,
                     {
        _client_coverage(
            "x.start_ts",
            "x.client_kind",
            "x.client_version",
            "x.coverage_start",
            "x.client_pass_start",
        )
    }
                         AS client_coverage_start,
                     {
        _client_coverage(
            "x.settled_ts",
            "x.client_kind",
            "x.client_version",
            "x.coverage_settled",
            "x.client_pass_settled",
        )
    }
                         AS client_coverage_settled
              FROM (SELECT z.*,
                           {_profile_pass("z.start_ts", "z.client_kind", "z.client_version")}
                               AS client_pass_start,
                           {_profile_pass("z.settled_ts", "z.client_kind", "z.client_version")}
                               AS client_pass_settled
                    FROM z) x) y"""
    session_model_metrics = f"""CREATE VIEW session_model_metrics AS
        SELECT session_id, model, COUNT(*) AS requests,
               COALESCE(SUM(agent_id IS NULL), 0) AS requests_main,
               COALESCE(SUM(agent_id IS NOT NULL), 0) AS requests_sub,
               {token_cols}
        FROM requests GROUP BY session_id, model"""
    return (
        *drops,
        flag_passes,
        requests_flagged,
        session_base,
        session_metrics,
        session_model_metrics,
    )
