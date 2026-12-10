"""SQL views joining facts to the flag log (ADR 0003 section 4). Computed, never stored.

Timestamps are all ``utc_iso`` form, so string order is time order, and a point 60 s or 120 s
later is the whole-second part moved and the fraction kept as text (SQLite's date functions
round to milliseconds, which would carry 59.9999995 into the next second). ``coverage`` mirrors
``flagstate.coverage``.
"""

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
    requests_flagged = f"""CREATE VIEW requests_flagged AS
        SELECT x.*, {_watermark("x.coverage", "x.ts")} AS flags_wm
        FROM (SELECT r.*, {_coverage("r.ts")} AS coverage FROM requests r) x"""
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
    session_metrics = f"""CREATE VIEW session_metrics AS
        SELECT y.*,
               {_watermark("y.coverage_start", "y.start_ts")} AS flags_wm_start,
               {_watermark("y.coverage_settled", "y.settled_ts")} AS flags_wm_settled,
               (SELECT COUNT(*) FROM flag_passes p
                WHERE p.ts > y.start_ts AND p.ts <= y.end_ts) AS flag_passes_during
        FROM (SELECT z.*, {_coverage("z.start_ts")} AS coverage_start,
                     {_coverage("z.settled_ts")} AS coverage_settled
              FROM session_base z) y"""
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
