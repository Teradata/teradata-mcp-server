from __future__ import annotations

"""Application factory for the Teradata MCP server.

High-level architecture:
- server.py is a thin entrypoint that parses CLI/env into a Settings object and
  calls create_mcp_app(settings), then runs the chosen transport.
- create_mcp_app builds a FastMCP instance, configures logging, adds middleware
  to capture per-request context (including stdio fast-path), sets up Teradata
  connections (and optional teradataml Feature Store), and registers tools,
  prompts and resources from both Python modules and YAML files.
- Tool handlers are plain Python functions named handle_<toolName> living under
  src/teradata_mcp_server/tools/*. They remain protocol-agnostic. At startup,
  we auto-wrap them with a small adapter so they appear as MCP tools with clean
  signatures. The adapter injects a DB connection and sets QueryBand from the
  request context when using HTTP.
"""
import asyncio
import inspect
import json
import os
import re
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from importlib.resources import files as pkg_files
from typing import Annotated, Any

import yaml
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Message
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field
from sqlalchemy.engine import Connection

from teradata_mcp_server import utils as config_utils
from teradata_mcp_server.config import Settings
from teradata_mcp_server.hook_loader import load_hooks
from teradata_mcp_server.hooks import ServerHooks, ToolCallContext
from teradata_mcp_server.middleware import RequestContextMiddleware
from teradata_mcp_server.tools import ContextCatalog
from teradata_mcp_server.tools.graph.graph_edge_contract import GRAPH_EDGE_CONTRACT
from teradata_mcp_server.tools.utils import (
    build_tdml_tool_docstring,
    get_anlytic_function_signature,
    get_dynamic_function_definition,
    get_partition_col_order_col_doc_string,
)
from teradata_mcp_server.tools.utils.factory import create_mcp_tool
from teradata_mcp_server.tools.utils.queryband import build_queryband
from teradata_mcp_server.utils import format_text_response, resolve_type_hint, setup_logging

_TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "tdvs_grant_user_permission": ToolAnnotations(read_only_hint=False, destructive_hint=True),
    "tdvs_revoke_user_permission": ToolAnnotations(read_only_hint=False, destructive_hint=True),
    "tdvs_destroy": ToolAnnotations(read_only_hint=False, destructive_hint=True),
}

_PREFIX_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "base_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "dba_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "sec_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "rag_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "qlty_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "graph_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "sql_": ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    "plot_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "tdvs_": ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    "bar_": ToolAnnotations(read_only_hint=False, destructive_hint=True),
    "tdml_": ToolAnnotations(read_only_hint=False, idempotent_hint=True),
}


def _quote_identifier(value: str) -> str:
    """Double-quote a Teradata SQL identifier, doubling embedded double quotes."""
    return '"' + value.replace('"', '""') + '"'


def _quote_table_ref(db_name: str, tbl_name: str) -> str:
    """Format an optional database and table name as separately quoted identifiers.

    Supports callers that pass a qualified ``db.table`` string in ``table_name``
    with ``database_name`` omitted by splitting once on ``.`` and quoting each part.
    """
    if db_name:
        return f"{_quote_identifier(db_name)}.{_quote_identifier(tbl_name)}"
    if "." in tbl_name:
        db_part, tbl_part = tbl_name.split(".", 1)
        return f"{_quote_identifier(db_part)}.{_quote_identifier(tbl_part)}"
    return _quote_identifier(tbl_name)


def _escape_sql_string(value: str) -> str:
    """Escape embedded single quotes for insertion inside a single-quoted SQL literal."""
    return value.replace("'", "''")


def _format_yaml_sql(
    sql: str, param_defs: dict[str, Any], kwargs: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Safely substitute {param} placeholders in YAML-defined SQL templates."""
    if "{" not in sql:
        return sql, kwargs

    format_keys = set(re.findall(r"\{(\w+)\}", sql))
    db_name = kwargs.get("database_name") or ""
    tbl_name = kwargs.get("table_name") or ""
    fmt: dict[str, Any] = {}

    for key in format_keys:
        if key == "table_ref":
            fmt[key] = _quote_table_ref(str(db_name), str(tbl_name))
            continue

        raw_val = kwargs.get(key)
        val_str = "" if raw_val is None else str(raw_val)
        param_meta = param_defs.get(key, {}) if isinstance(param_defs, dict) else {}
        type_hint = str(param_meta.get("type_hint", "str")).strip().lower()

        if f"'{{{key}}}'" in sql:
            fmt[key] = _escape_sql_string(val_str)
        elif type_hint in ("int", "integer"):
            fmt[key] = str(int(raw_val))
        else:
            fmt[key] = _quote_identifier(val_str)

    if "table_ref" in format_keys:
        format_keys.update({"database_name", "table_name"})

    formatted_sql = sql.format_map(fmt)
    bind_kwargs = {k: v for k, v in kwargs.items() if k not in format_keys}
    return formatted_sql, bind_kwargs


def _annotations_for(tool_name: str) -> ToolAnnotations | None:
    if tool_name in _TOOL_ANNOTATIONS:
        return _TOOL_ANNOTATIONS[tool_name]
    for prefix, ann in _PREFIX_ANNOTATIONS.items():
        if tool_name.startswith(prefix):
            return ann
    return None


def _guard_bar_manageDsaDiskFileSystem(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    operation = kwargs.get("operation")
    if operation not in ("delete_all", "remove"):
        return None
    path = kwargs.get("file_system_path", "<unspecified>")
    verb = "Delete all data in" if operation == "delete_all" else "Remove"
    return ("DSA Disk File System: " + operation, f"{verb} disk file system '{path}'. This cannot be undone.")


def _guard_bar_manageMediaServer(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    if kwargs.get("operation") != "delete":
        return None
    server_name = kwargs.get("server_name", "<unspecified>")
    return ("Delete Media Server", f"Delete media server '{server_name}'. This cannot be undone.")


def _guard_bar_manageTeradataSystem(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    if kwargs.get("operation") != "delete_system":
        return None
    system_name = kwargs.get("system_name", "<unspecified>")
    return (
        "Delete Teradata System",
        f"Delete configured Teradata system '{system_name}' from DSA. This cannot be undone.",
    )


def _guard_bar_manageDiskFileTargetGroup(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    if kwargs.get("operation") != "delete":
        return None
    name = kwargs.get("target_group_name", "<unspecified>")
    extra = " and all associated backup data" if kwargs.get("delete_all_data") else ""
    return ("Delete Target Group", f"Delete target group '{name}'{extra}. This cannot be undone.")


def _guard_bar_manageJob(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    operation = kwargs.get("operation")
    job_name = kwargs.get("job_name", "<unspecified>")
    if operation == "delete":
        return ("Delete Job", f"Permanently delete DSA job '{job_name}' from the repository. This cannot be undone.")
    if operation == "run":
        return (
            "Run Job",
            f"Execute DSA job '{job_name}'. This starts a real backup/restore operation against the Teradata system.",
        )
    return None


def _guard_tdvs_grant_user_permission(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    vs_name = kwargs.get("vs_name", "<unspecified>")
    user_name = kwargs.get("user_name", "<unspecified>")
    permission = kwargs.get("permission", "<unspecified>")
    return ("Grant Permission", f"Grant '{permission}' permission to user '{user_name}' on vector store '{vs_name}'.")


def _guard_tdvs_revoke_user_permission(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    vs_name = kwargs.get("vs_name", "<unspecified>")
    user_name = kwargs.get("user_name", "<unspecified>")
    permission = kwargs.get("permission", "<unspecified>")
    return (
        "Revoke Permission",
        f"Revoke '{permission}' permission from user '{user_name}' on vector store '{vs_name}'.",
    )


def _guard_tdvs_destroy(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    vs_name = kwargs.get("vs_name", "<unspecified>")
    return ("Destroy Vector Store", f"Permanently destroy vector store '{vs_name}'. This cannot be undone.")


_GUARD_CHECKS: dict[str, Callable[[dict[str, Any]], tuple[str, str] | None]] = {
    "bar_manageDsaDiskFileSystem": _guard_bar_manageDsaDiskFileSystem,
    "bar_manageMediaServer": _guard_bar_manageMediaServer,
    "bar_manageTeradataSystem": _guard_bar_manageTeradataSystem,
    "bar_manageDiskFileTargetGroup": _guard_bar_manageDiskFileTargetGroup,
    "bar_manageJob": _guard_bar_manageJob,
    "tdvs_grant_user_permission": _guard_tdvs_grant_user_permission,
    "tdvs_revoke_user_permission": _guard_tdvs_revoke_user_permission,
    "tdvs_destroy": _guard_tdvs_destroy,
}


def create_mcp_app(settings: Settings):
    """Create and configure the FastMCP app with middleware, tools, prompts, resources."""
    logger = setup_logging(settings.logging_level, settings.mcp_transport)

    # Set global config directory for layered configuration loading
    from pathlib import Path

    from teradata_mcp_server import config_loader

    config_dir = Path(settings.config_dir).resolve() if settings.config_dir else Path.cwd()
    config_loader.set_global_config_dir(config_dir)
    logger.info(f"Configuration directory set to: {config_dir}")

    # Load tool module loader via teradata tools package
    try:
        from teradata_mcp_server import tools as td
    except ImportError:
        import tools as td  # type: ignore[no-redef]  # dev fallback

    # Profiles (load via utils to honor packaged + working-dir overrides)
    profile_name = settings.profile
    if not profile_name:
        logger.info("No profile specified, load all tools, prompts and resources.")
    config = config_utils.get_profile_config(profile_name)

    # Feature flags from profiles
    enable_efs = bool(any(re.match(pattern, "fs_*") for pattern in config.get("tool", [])))
    enable_tdvs = bool(any(re.match(pattern, "tdvs_*") for pattern in config.get("tool", [])))
    enable_bar = bool(any(re.match(pattern, "bar_*") for pattern in config.get("tool", [])))
    enable_chat = bool(any(re.match(pattern, "chat_*") for pattern in config.get("tool", [])))

    enable_analytic_functions = bool(profile_name and profile_name == "dataScientist")

    # State holder — replaces nonlocal pattern; lifespan owns the lifecycle
    from teradata_mcp_server.tools.utils.task_runner import TaskManager

    class _ConnState:
        tdconn = None
        fs_config = None
        task_manager = TaskManager()

    _state = _ConnState()

    def get_db_user() -> str | None:
        """Return the database username from the TDConn connection string."""
        return getattr(_state.tdconn, "_db_user", None)

    # BAR (Backup and Restore) system dependencies (optional)
    if enable_bar:
        try:
            # Check for BAR system availability by importing required modules
            import requests  # type: ignore[import-untyped]

            from teradata_mcp_server.tools.bar.dsa_client import DSAClient

            # Verify DSA connection if environment variables are set
            dsa_base_url = os.getenv("DSA_BASE_URL")
            dsa_host = os.getenv("DSA_HOST")
            dsa_port = os.getenv("DSA_PORT")
            if dsa_base_url or (dsa_host and dsa_port):
                logger.info("BAR system configured with DSA connection")
            else:
                logger.warning(
                    "BAR tools enabled but DSA connection not configured (missing DSA_BASE_URL or DSA_HOST/DSA_PORT) - disabling BAR functionality"
                )
                enable_bar = False
        except (AttributeError, ImportError, ModuleNotFoundError) as e:
            logger.warning(f"BAR system dependencies not available - disabling BAR functionality: {e}")
            enable_bar = False

    # Chat Completion module validation (optional)
    if enable_chat:
        try:
            from teradata_mcp_server.tools.chat.chat_tools import load_chat_config

            # Test 1: Check if base_url and model are set in chat_config.yml
            chat_config = load_chat_config()
            base_url = chat_config.get("base_url", "").strip()
            model = chat_config.get("model", "").strip()
            function_db = chat_config.get("databases", {}).get("function_db", "").strip()

            if not base_url or not model:
                logger.warning(
                    f"Chat completion config missing required parameters "
                    f"(base_url: {'set' if base_url else 'not set'}, "
                    f"model: {'set' if model else 'not set'}) - "
                    f"disabling chat completion functionality"
                )
                enable_chat = False
            elif not function_db:
                logger.warning(
                    "Chat completion config missing function database "
                    "(databases.function_db not set) - disabling chat completion functionality"
                )
                enable_chat = False
            else:
                logger.info(
                    "Chat completion config validated (base_url, model, function_db set). "
                    "Database validation (function existence and permissions) will run at server startup via lifespan."
                )

        except (AttributeError, ImportError, ModuleNotFoundError) as e:
            logger.warning(f"Chat completion module not available - disabling chat completion functionality: {e}")
            enable_chat = False
        except Exception as e:
            logger.warning(f"Error loading chat completion config - disabling chat completion functionality: {e}")
            enable_chat = False

    # Lifespan: owns TDConn lifecycle — guaranteed cleanup on shutdown
    @asynccontextmanager
    async def teradata_lifespan(server):
        # ── Startup ──────────────────────────────────────────────────────
        _state.tdconn = td.TDConn(settings=settings)

        # Warm up the connection pool to avoid first-request hangs.
        # In some network environments (e.g. GCP VMs with stateful firewalls or NAT),
        # the first TCP connection to Teradata stalls until the network path is established.
        # Connecting eagerly at startup surfaces the hang here rather than blocking the
        # first tool call — and ensures at least one pooled connection is ready. (#474)
        if getattr(_state.tdconn, "engine", None):
            try:
                with _state.tdconn.engine.connect() as _warm_conn:
                    _warm_conn.exec_driver_sql("SELECT 1")
                logger.info("Database connection pool warmed up successfully")
            except Exception as _warm_err:
                logger.warning(
                    f"Database connection pool warm-up failed (tools will attempt to reconnect on first use): {_warm_err}"
                )

        _af_enabled = enable_analytic_functions
        if enable_efs or _af_enabled:
            try:
                import teradataml as tdml

                if getattr(_state.tdconn, "engine", None):
                    tdml.create_context(tdsqlengine=_state.tdconn.engine)
            except (AttributeError, ImportError, ModuleNotFoundError) as e:
                logger.warning(f"teradataml not installed - disabling analytic functions: {e}")
                _af_enabled = False
            except Exception as e:
                logger.warning(f"Error creating teradataml context - disabling analytic functions: {e}")
                _af_enabled = False

        if enable_efs:
            try:
                from teradata_mcp_server.tools.fs.fs_utils import FeatureStoreConfig

                _state.fs_config = FeatureStoreConfig()
                try:
                    import teradataml as tdml  # noqa: F811
                except (AttributeError, ImportError, ModuleNotFoundError):
                    logger.warning("teradataml not installed; EFS tools will operate without a teradataml context")
            except (AttributeError, ImportError, ModuleNotFoundError) as e:
                logger.warning(f"Feature Store module not available - disabling EFS functionality: {e}")

        if len(os.getenv("TD_BASE_URL", "").strip()) > 0:
            try:
                from teradata_mcp_server.tools.tdvs.tdvs_utilies import create_teradataml_context

                create_teradataml_context()
                logger.info("TeradataVectorStore connection established")
            except Exception as e:
                logger.error(f"Unable to establish connection to Teradata Vector Store, disabling: {e}")

        if enable_chat and getattr(_state.tdconn, "engine", None):
            try:
                with _state.tdconn.engine.connect() as conn:
                    from sqlalchemy import text

                    from teradata_mcp_server.tools.chat.chat_tools import load_chat_config

                    chat_config = load_chat_config()
                    function_db = chat_config.get("databases", {}).get("function_db", "").strip()
                    if function_db:
                        check_function_sql = text(f"""
                            SELECT 1
                            FROM DBC.FunctionsV
                            WHERE DatabaseName = '{function_db}'
                            AND FunctionName = 'CompleteChat'
                        """)
                        result = conn.execute(check_function_sql)
                        function_exists = result.fetchone() is not None
                        if not function_exists:
                            logger.warning(
                                f"CompleteChat function not found in database '{function_db}' - "
                                f"chat completion tools may fail at invocation time"
                            )
                        else:
                            username_result = conn.execute(text("SELECT USER"))
                            username_row = username_result.fetchone()
                            if username_row:
                                current_user = username_row[0]
                                check_permission_sql = text(f"""
                                    SELECT 1
                                    FROM DBC.AllRightsVX
                                    WHERE UPPER(UserName) = UPPER('{current_user}')
                                    AND UPPER(DatabaseName) = UPPER('{function_db}')
                                    AND (
                                        (UPPER(TableName) = UPPER('CompleteChat') AND AccessRight = 'EF')
                                        OR
                                        (TableName = 'All' AND AccessRight = 'EF')
                                    )
                                """)
                                result = conn.execute(check_permission_sql)
                                if result.fetchone() is None:
                                    logger.warning(
                                        f"User '{current_user}' may lack EXECUTE FUNCTION permission "
                                        f"on {function_db}.CompleteChat - "
                                        f"chat completion tools may fail at invocation time"
                                    )
                                else:
                                    logger.info(
                                        f"Chat completion module validated successfully "
                                        f"(user: {current_user}, function: {function_db}.CompleteChat)"
                                    )
            except Exception as db_error:
                logger.info(
                    f"Chat completion DB validation skipped at startup: {db_error}. "
                    f"Function existence and permissions will be validated on first tool use."
                )

        # tdml_* dynamic tool registration (requires live teradataml context)
        if _af_enabled:
            import teradataml as tdml  # noqa: F811

            from teradata_mcp_server.tools.constants import TD_ANALYTIC_FUNCS as funcs

            tdml_processed_funcs = set(tdml.analytics.json_parser.json_store._JsonStore._get_function_list()[0].keys())

            for func_name, summary in funcs.items():
                if func_name not in tdml_processed_funcs:
                    logger.warning(f"Function {func_name} is not available. Hence not adding it. ")
                    continue

                func_metadata = tdml.analytics.json_parser.json_store._JsonStore.get_function_metadata(func_name)
                func_params = func_metadata.function_params

                inp_data = [t.get_lang_name() for t in func_metadata.input_tables]
                partition_order_cols = []
                for table in inp_data:
                    func_params[f"{table}_partition_column"] = None
                    func_params[f"{table}_order_column"] = None
                    partition_order_cols.append(get_partition_col_order_col_doc_string(table))

                func_args_str = get_anlytic_function_signature(func_params)

                full_func_name = "tdml_" + func_name
                func_str = get_dynamic_function_definition().format(
                    analytic_function=full_func_name,
                    doc_string=summary,
                    func_args_str=func_args_str,
                    tables_to_df=json.dumps(inp_data),
                    task_manager="_state.task_manager",
                    submit_as_task="False",  # Future: enable via client API
                )

                doc_string = build_tdml_tool_docstring(summary, func_metadata, partition_order_cols)

                exec(func_str, globals())

                func = globals()[full_func_name]

                server.tool(name=full_func_name, description=doc_string, annotations=_annotations_for(full_func_name))(
                    func
                )

        # Registry tools initial load (moved from factory — runs once at startup with live connection)
        if registry_db and getattr(_state.tdconn, "engine", None):
            ts = load_registry_tools()
            if ts:
                middleware.registry_tools_loaded_ts = ts

        # Background registry refresh task (v4 sessionless: on_initialize no longer fires)
        # Instead of waiting for session handshakes, periodically refresh from the database.
        refresh_task = None
        if registry_db and getattr(_state.tdconn, "engine", None):

            async def background_registry_refresh():
                """Periodically refresh registry tools from database."""
                while True:
                    try:
                        await asyncio.sleep(settings.registry_refresh_interval)
                        logger.debug(
                            f"Background registry refresh triggered (interval={settings.registry_refresh_interval}s)"
                        )
                        # Use the watermark from middleware to load only new/updated tools
                        new_ts = load_registry_tools(middleware.registry_tools_loaded_ts)
                        if new_ts:
                            middleware.registry_tools_loaded_ts = new_ts
                            logger.info(f"Background registry refresh completed, watermark={new_ts}")
                    except asyncio.CancelledError:
                        logger.debug("Background registry refresh task cancelled on shutdown")
                        break
                    except Exception as e:
                        logger.error(f"Error in background registry refresh: {e}", exc_info=True)

            refresh_task = asyncio.create_task(background_registry_refresh())
            logger.info(f"Background registry refresh task started (interval={settings.registry_refresh_interval}s)")

        # ── Yield ─────────────────────────────────────────────────────────
        try:
            yield
        finally:
            # ── Shutdown ──────────────────────────────────────────────────
            # Cancel background refresh task if running
            if refresh_task and not refresh_task.done():
                refresh_task.cancel()
                with suppress(asyncio.CancelledError):
                    await refresh_task
                logger.debug("Background registry refresh task cancelled")

            if _state.tdconn and getattr(_state.tdconn, "engine", None):
                _state.tdconn.engine.dispose()
                logger.info("TDConn engine disposed on shutdown")
            _state.tdconn = None
            _state.fs_config = None

    mcp = FastMCP(
        "teradata-mcp-server",
        lifespan=teradata_lifespan,
        mask_error_details=True,
        cache_ttl=300,  # 5 minutes for read-only tools
        cache_scope="public",  # Shareable across users for read-only query results
    )

    # Middleware (auth + request context)
    # Note: registry_load_callback will be set later after load_registry_tools is defined
    from fastmcp.server.middleware.error_handling import ErrorHandlingMiddleware

    from teradata_mcp_server.tools.auth_cache import SecureAuthCache

    auth_cache = SecureAuthCache(ttl_seconds=settings.auth_cache_ttl)

    middleware = RequestContextMiddleware(
        logger=logger,
        auth_cache=auth_cache,
        tdconn_supplier=lambda: _state.tdconn,
        auth_mode=settings.auth_mode,
    )
    mcp.add_middleware(ErrorHandlingMiddleware(logger=logger, include_traceback=True))
    mcp.add_middleware(middleware)

    if settings.mcp_transport == "streamable-http":
        from fastmcp.server.middleware.ping import PingMiddleware

        mcp.add_middleware(PingMiddleware(interval_ms=settings.ping_interval * 1000))
        logger.info(f"PingMiddleware registered (interval={settings.ping_interval}s)")

    # Adapters (inlined for simplicity)
    import socket

    hostname = socket.gethostname()
    process_id = f"{hostname}:{os.getpid()}"

    # Load optional extension hooks (no-op ServerHooks() when not configured)
    hooks: ServerHooks = load_hooks(settings.hooks_module) if settings.hooks_module else ServerHooks()

    def _fire_hook(hook, *hook_args):
        if hook is None:
            return
        try:
            hook(*hook_args)
        except Exception as exc:
            logger.warning("Hook %r raised: %s", getattr(hook, "__name__", hook), exc, exc_info=True)

    def execute_db_tool(tool, *args, **kwargs):
        """Execute a handler with a DB connection and MCP concerns.

        - Detects whether the handler expects a SQLAlchemy Connection or a raw
          DB-API connection and injects appropriately.
        - QueryBand (sessionless behavior): Sets Teradata QueryBand on EVERY request,
          not cached per-session. This is correct for v4 sessionless protocol where each
          request is independent with its own request_id, session_id, and context. The
          RequestContext captured by middleware reflects per-request values from headers
          and FastMCP context. If a tool makes multiple DB calls via the same connection,
          QueryBand is set once and reused (standard Teradata behavior).
        - Formats return values into FastMCP content and captures exceptions with
          context for easier debugging.
        """
        tool_name = kwargs.pop("tool_name", getattr(tool, "__name__", "unknown_tool"))
        request_context = kwargs.pop("_request_context", None)
        tdconn_local = _state.tdconn

        if not getattr(tdconn_local, "engine", None):
            raise ToolError("Database connection not available — server may still be starting up")

        sig = inspect.signature(tool)
        first_param = next(iter(sig.parameters.values()))
        ann = first_param.annotation
        use_sqla = inspect.isclass(ann) and issubclass(ann, Connection)

        hook_ctx = ToolCallContext(
            tool_name=tool_name,
            kwargs=dict(kwargs),
            request_context=request_context,
            engine=tdconn_local.engine,
            profile_name=profile_name,
            db_user=get_db_user(),
        )
        _fire_hook(hooks.on_tool_call, hook_ctx)

        try:
            if use_sqla:
                from sqlalchemy import text

                with tdconn_local.engine.connect() as conn:
                    qb = build_queryband(
                        application=mcp.name,
                        profile=profile_name,
                        process_id=process_id,
                        tool_name=tool_name,
                        request_context=request_context,
                        db_user=get_db_user(),
                    )
                    try:
                        conn.execute(text(f"SET QUERY_BAND = '{qb}' FOR SESSION"))
                        logger.debug(f"QueryBand set: {qb}")
                        logger.debug(f"Tool request context: {request_context}")
                    except Exception as qb_error:
                        logger.debug(f"Could not set QueryBand: {qb_error}")
                        # If in Basic auth, do not run the tool without proxying
                        if request_context and str(getattr(request_context, "auth_scheme", "")).lower() == "basic":
                            raise ToolError(
                                f"Cannot run tool '{tool_name}': failed to set QueryBand for Basic auth. Error: {qb_error}"
                            ) from None
                    result = tool(conn, *args, **kwargs)
            else:
                raw = tdconn_local.engine.raw_connection()
                try:
                    qb = build_queryband(
                        application=mcp.name,
                        profile=profile_name,
                        process_id=process_id,
                        tool_name=tool_name,
                        request_context=request_context,
                        db_user=get_db_user(),
                    )
                    try:
                        cursor = raw.cursor()
                        cursor.execute(f"SET QUERY_BAND = '{qb}' FOR SESSION")
                        cursor.close()
                        logger.debug(f"QueryBand set: {qb}")
                        logger.debug(f"Tool request context: {request_context}")
                    except Exception as qb_error:
                        logger.debug(f"Could not set QueryBand: {qb_error}")
                        if request_context and str(getattr(request_context, "auth_scheme", "")).lower() == "basic":
                            raise ToolError(
                                f"Cannot run tool '{tool_name}': failed to set QueryBand for Basic auth. Error: {qb_error}"
                            ) from None
                    result = tool(raw, *args, **kwargs)
                finally:
                    raw.close()
            _fire_hook(hooks.on_tool_result, hook_ctx, result)
            return format_text_response(result)
        except ToolError:
            raise
        except Exception as e:
            _fire_hook(hooks.on_tool_error, hook_ctx, e)
            logger.error(
                f"Error in execute_db_tool: {e}", exc_info=True, extra={"session_info": {"tool_name": tool_name}}
            )
            raise ToolError("Database operation failed") from None

    def make_tool_wrapper(func):
        """Create an MCP-facing wrapper for a handle_* function.

        - Removes internal parameters (conn, tool_name, fs_config) from the MCP
          signature while still injecting them into the underlying handler.
        - Preserves the handler's parameter names and types so MCP clients can
          render friendly forms.
        """
        sig = inspect.signature(func)
        inject_kwargs = {}
        removable = {"conn", "tool_name"}
        if "fs_config" in sig.parameters:
            inject_kwargs["fs_config"] = _state.fs_config
            removable.add("fs_config")

        params = [
            p
            for name, p in sig.parameters.items()
            if name not in removable
            and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ]
        new_sig = sig.replace(parameters=params)

        # Create executor function that will be run in thread
        def executor(**kwargs):
            return execute_db_tool(func, **kwargs)

        guard_tool_name = getattr(func, "__name__", "").removeprefix("handle_")

        return create_mcp_tool(
            executor_func=executor,
            signature=new_sig,
            inject_kwargs=inject_kwargs,
            validate_required=False,
            tool_name=getattr(func, "__name__", "wrapped_tool"),
            tool_description=func.__doc__,
            guard=_GUARD_CHECKS.get(guard_tool_name),
        )

    # If progressive disclosure enabled, initialize context catalog and search/execute tools
    if settings.progressive_disclosure:
        context_catalog = ContextCatalog()
        logger.info("Progressive disclosure mode enabled - tools will be registered in catalog")

        # MCP tool to search for tools in the context catalog
        @mcp.tool(name="search_tool")
        def search_tool(
            query: Annotated[str, "Tool name or keywords to search for. Leave empty to list all tools."] = "",
            limit: Annotated[int, "Maximum number of results for approximate matches"] = 10,
        ):
            """Search for available tools - supports three modes based on the query.

            THREE MODES:

            1. LIST ALL (empty query):
               - Returns: All tool names only (no details)
               - Use: To discover what tools exist
               - Example: search_tool("") or search_tool()

            2. EXACT MATCH (query = exact tool name):
               - Returns: Full documentation with complete parameters
               - Use: To get complete details about a specific tool
               - Example: search_tool("base_readQuery")

            3. SEARCH (query = keywords):
               - Returns: Short summaries of matching tools
               - Use: To find tools related to a topic
               - Example: search_tool("table list")

            WORKFLOW:
            1. List all tools: search_tool("")
            2. Find relevant tools: search_tool("table")
            3. Get full docs: search_tool("base_tableList")
            4. Execute: execute_tool("base_tableList", {"database_name": "demo"})
            """
            try:
                results = context_catalog.search_tools(query, limit)
                return format_text_response(json.dumps({"status": "success", "results": results}, default=str))
            except Exception as e:
                logger.error(f"Error in search_tool: {e}", exc_info=True)
                raise ToolError(str(e)) from None

        # MCP tool to execute a tool in the context catalog
        @mcp.tool(name="execute_tool")
        def execute_tool(
            tool_name: Annotated[str, "Name of the tool to execute (from search_tool results)"],
            arguments: Annotated[dict[str, Any] | None, "Dictionary of arguments to pass to the tool"] = None,
        ):
            """Execute a tool by name with provided arguments.

            First use search_tool to find available tools, then execute them here.
            The tool will validate arguments and execute the database operation.

            Example: execute_tool("base_tableList", {"database_name": "demo"})
            """
            try:
                if arguments is None:
                    arguments = {}

                # Validate tool exists
                metadata = context_catalog.get_tool(tool_name)
                if not metadata:
                    raise ToolError(f"Tool '{tool_name}' not found. Use search_tool to find available tools.")

                # Validate arguments
                valid, error_msg = context_catalog.validate_arguments(tool_name, **arguments)
                if not valid:
                    raise ToolError(f"Invalid arguments: {error_msg}")

                # Execute using existing infrastructure
                return execute_db_tool(metadata.func, tool_name=tool_name, **arguments)
            except ToolError:
                raise
            except Exception as e:
                logger.error(f"Error in execute_tool: {e}", exc_info=True)
                raise ToolError(str(e)) from None

    # Register code tools via module loader
    module_loader = td.initialize_module_loader(config)
    if module_loader:
        all_functions = module_loader.get_all_functions()
        registered_count = 0

        # Get enabled tags from the profile configuration
        enabled_tags = module_loader.get_enabled_tags(config)
        all_possible_tags = set(module_loader.MODULE_MAP.keys())
        disabled_tags = all_possible_tags - enabled_tags

        logger.info(f"Profile-based module loading: enabled_tags={enabled_tags}, disabled_tags={disabled_tags}")

        for name, func in all_functions.items():
            if not (inspect.isfunction(func) and name.startswith("handle_")):
                continue
            tool_name = name[len("handle_") :]
            if not any(re.match(p, tool_name) for p in config.get("tool", [])):
                continue
            # Skip template tools (used for developer reference only)
            if tool_name.startswith("tmpl_"):
                logger.debug(f"Skipping template tool: {tool_name}")
                continue
            # Skip BAR tools if BAR functionality is disabled
            if tool_name.startswith("bar_") and not enable_bar:
                logger.info(f"Skipping BAR tool: {tool_name} (BAR functionality disabled)")
                continue
            # Skip chat completion tools if chat completion functionality is disabled
            if tool_name.startswith("chat_") and not enable_chat:
                logger.info(f"Skipping chat completion tool: {tool_name} (chat completion functionality disabled)")
                continue

            # Extract module tag from tool name prefix
            tool_tag = tool_name.split("_")[0] if "_" in tool_name else "misc"

            # Register tools for MCP access. We have two modes:
            #    - Static registration: Individual MCP tools via @mcp.tool decorator, all listed in list_tools()
            #    - Progressive disclosure: Tools registered in catalog, accessed via search_tool() and execute_tool()
            if settings.progressive_disclosure:
                # Determine category from tool prefix
                category = tool_tag
                context_catalog.register_tool(func, category=category)
                registered_count += 1
                logger.debug(f"Registered tool in catalog: {tool_name} (category: {category})")

                # Always register base_readQuery as a direct MCP tool (core tool)
                if tool_name == "base_readQuery":
                    wrapped = make_tool_wrapper(func)
                    mcp.tool(
                        name=tool_name,
                        description=wrapped.__doc__,
                        annotations=_annotations_for(tool_name),
                        tags={tool_tag},
                    )(wrapped)
                    logger.info(f"Registered core tool as direct MCP tool: {tool_name}")
            else:
                # Static mode: register all tools as MCP tools
                wrapped = make_tool_wrapper(func)
                mcp.tool(
                    name=tool_name,
                    description=wrapped.__doc__,
                    annotations=_annotations_for(tool_name),
                    tags={tool_tag},
                )(wrapped)
                registered_count += 1
                logger.debug(f"Registered MCP tool: {tool_name}")

        # Disable tags that are not in the enabled set (implements profile-based filtering)
        if disabled_tags:
            mcp.disable(tags=disabled_tags)
            logger.info(f"Disabled tags for tools not in profile: {disabled_tags}")

        if settings.progressive_disclosure:
            logger.info(f"Progressive disclosure: Registered {registered_count} tools in catalog")
            logger.info("MCP exposes: search_tool, execute_tool, base_readQuery")
        else:
            logger.info(f"Static mode: Registered {registered_count} MCP tools")
    else:
        logger.warning("No module loader available, skipping code-defined tool registration")

    # Load YAML-defined tools/resources/prompts from config directory
    custom_object_files: list[Any] = [
        config_dir / file for file in os.listdir(config_dir) if file.endswith("_objects.yml")
    ]
    if custom_object_files:
        logger.info(
            f"Found {len(custom_object_files)} custom object files in config directory: {[f.name for f in custom_object_files]}"
        )
    if module_loader and profile_name:
        profile_yml_files = module_loader.get_required_yaml_paths()
        custom_object_files.extend(profile_yml_files)
        logger.info(f"Loading YAML files for profile '{profile_name}': {len(profile_yml_files)} files")
    else:
        tool_yml_resources = []
        tools_pkg_root = pkg_files("teradata_mcp_server").joinpath("tools")
        if tools_pkg_root.is_dir():
            for subpkg in tools_pkg_root.iterdir():
                if subpkg.is_dir():
                    for entry in subpkg.iterdir():
                        if entry.is_file() and entry.name.endswith(".yml"):
                            tool_yml_resources.append(entry)
        custom_object_files.extend(tool_yml_resources)
        logger.info(f"Loading all YAML files (no specific profile): {len(tool_yml_resources)} files")

    custom_objects: dict[str, Any] = {}
    custom_glossary: dict[str, Any] = {}
    for file in custom_object_files:
        try:
            if hasattr(file, "read_text"):
                file_text = file.read_text(encoding="utf-8")
            else:
                with open(file, encoding="utf-8", errors="replace") as f:
                    file_text = f.read()
            loaded = yaml.safe_load(file_text)
            if loaded:
                custom_objects.update(loaded)
        except Exception as e:
            logger.error(f"Failed to load YAML from {file}: {e}")

    # Prompt helpers
    def make_custom_prompt(prompt_name: str, prompt: str, desc: str, parameters: dict | None = None):
        if parameters is None or len(parameters) == 0:

            async def _dynamic_prompt():
                return Message(role="user", content=TextContent(type="text", text=prompt))

            _dynamic_prompt.__name__ = prompt_name
            return mcp.prompt(description=desc)(_dynamic_prompt)
        else:
            param_objects: list[inspect.Parameter] = []
            annotations: dict[str, Any] = {}
            for param_name, meta in parameters.items():
                meta_val = meta or {}
                type_hint_raw = meta_val.get("type_hint", "str")
                type_hint = resolve_type_hint(type_hint_raw)
                required = meta_val.get("required", True)
                desc_txt = meta_val.get("description", "")
                # Get the type name for display
                type_name = type_hint.__name__ if hasattr(type_hint, "__name__") else str(type_hint_raw)
                desc_txt += f" (type: {type_name})"
                if required and "default" not in meta_val:
                    default_value = Field(..., description=desc_txt)
                else:
                    default_value = Field(default=meta_val.get("default", None), description=desc_txt)
                param_objects.append(
                    inspect.Parameter(
                        param_name,
                        kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        default=default_value,
                        annotation=type_hint,
                    )
                )
                annotations[param_name] = type_hint
            sig = inspect.Signature(param_objects)

            async def _dynamic_prompt_with_params(**kwargs: Any):  # type: ignore[no-untyped-def]
                missing = [
                    name
                    for name, meta in parameters.items()
                    if (meta or {}).get("required", True) and name not in kwargs
                ]
                if missing:
                    raise ValueError(f"Missing parameters: {missing}")
                formatted_prompt = prompt.format(**kwargs)
                return Message(role="user", content=TextContent(type="text", text=formatted_prompt))

            _dynamic_prompt_with_params.__signature__ = sig  # type: ignore[attr-defined]
            _dynamic_prompt_with_params.__annotations__ = annotations
            _dynamic_prompt_with_params.__name__ = prompt_name
            return mcp.prompt(description=desc)(_dynamic_prompt_with_params)

    def create_custom_query_handler(name, tool):
        """
        Create a handler function for a custom query tool (from YAML).

        This creates a handle_* style function that can be registered in the catalog
        or wrapped as an MCP tool, just like Python-defined tools.

        Returns: (handler_function, description, signature)
        """
        description = tool.get("description", "")
        param_defs = tool.get("parameters", {})
        parameters = []

        # Build docstring with parameters
        docstring_parts = [description]
        if True:  # Always show Arguments section to include persist
            docstring_parts.append("\nArguments:")
            for param_name, p in param_defs.items():
                param_desc = p.get("description", "")
                docstring_parts.append(f"  {param_name} - {param_desc}")
            # Add persist parameter documentation
            docstring_parts.append(
                "  persist - If True, materializes result as a volatile table and returns table name"
            )

        # Add required 'conn' parameter at the beginning (for catalog compatibility)
        # Connection annotation is required so execute_db_tool injects a SQLAlchemy connection
        parameters.append(
            inspect.Parameter("conn", kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Connection)
        )

        # Add tool_name parameter (internal, will be filtered out)
        parameters.append(inspect.Parameter("tool_name", kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None))

        # Add persist parameter (for materializing results as volatile table)
        persist_description = "If True, materializes result as a volatile table and returns table name"
        parameters.append(
            inspect.Parameter(
                "persist",
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=False,
                annotation=Annotated[bool, persist_description],
            )
        )

        # Add custom parameters - separate required and optional
        required_params = []
        optional_params = []

        for param_name, p in param_defs.items():
            param_description = p.get("description", "")
            type_hint_raw = p.get("type_hint", "str")
            type_hint = resolve_type_hint(type_hint_raw)
            default = _yaml_parameter_default(p)
            annotation = _yaml_parameter_annotation(type_hint, param_description, default)

            param = inspect.Parameter(
                param_name, kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, default=default, annotation=annotation
            )

            if default is inspect.Parameter.empty:
                required_params.append(param)
            else:
                optional_params.append(param)

        # Build signature with correct order: conn, required_custom_params, tool_name, persist (both with defaults), optional_custom_params
        sig = inspect.Signature([parameters[0]] + required_params + [parameters[1], parameters[2]] + optional_params)

        # Create the handler function (like handle_* functions)
        def handler(conn: Connection, tool_name=None, **kwargs):
            """Custom YAML-defined query tool handler."""
            sql, bind_kwargs = _format_yaml_sql(tool["sql"], param_defs, kwargs)
            return td.handle_base_readQuery(conn, sql, tool_name=tool_name or name, **bind_kwargs)

        # Set metadata on the handler
        handler.__name__ = f"handle_{name}"
        handler.__doc__ = "\n".join(docstring_parts)
        handler.__signature__ = sig

        return handler

    def _yaml_parameter_default(param_def: dict) -> Any:
        """Resolve YAML parameter requiredness to an inspect default."""
        if "default" in param_def:
            return param_def["default"]
        if param_def.get("optional") is True or param_def.get("required") is False:
            return None
        return inspect.Parameter.empty

    def _yaml_parameter_annotation(type_hint: type, description: str, default: Any) -> Any:
        annotation_type = type_hint | None if default is None else type_hint
        return Annotated[annotation_type, description] if description else annotation_type

    def _is_nullish_yaml_param_value(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().lower() in {"", "no value", "null", "none", "na", "n/a"}
        return False

    def _is_meaningful_yaml_param_value(value: Any) -> bool:
        return not _is_nullish_yaml_param_value(value)

    def _normalise_yaml_optional_params(param_defs: dict, kwargs: dict) -> dict:
        normalised = dict(kwargs)
        for param_name, param_def in param_defs.items():
            if _yaml_parameter_default(param_def) is None and _is_nullish_yaml_param_value(normalised.get(param_name)):
                normalised[param_name] = None
        return normalised

    """
    Generate a SQL generation function that returns a query string for a given cube definition and tool parameters (grain, measures, filters...).
    """

    def generate_cube_query_tool(name, cube):
        """
        Generate a function to create aggregation SQL from a cube definition.

        :param cube: The cube definition
        :return: A SQL query string generator function taking dimensions and measures as comma-separated strings.
        """

        def _is_table_ref(sql_str: str) -> bool:
            """Return True if sql_str is a bare table/view reference (no whitespace → not a query)."""
            return " " not in sql_str.strip() and "\n" not in sql_str.strip()

        def _source_clause(sql_str: str, alias: str) -> str:
            """Wrap a query in parentheses with alias, or use a table ref directly."""
            stripped = sql_str.strip()
            if _is_table_ref(stripped):
                return f"{stripped} AS {alias}"
            return f"(\n{stripped}\n) AS {alias}"

        def _join_on(join_def: dict) -> str:
            """Return the join ON condition.

            YAML 1.1 (used by PyYAML) treats the unquoted key ``on:`` as the Python
            boolean ``True``.  We check both the boolean and string forms so that users
            can write ``on: "..."`` in their YAML files without needing to quote the key.
            """
            return str(join_def.get("on", join_def.get(True, "")))

        def _extract_param_refs(text: str) -> set:
            """Return the set of :param_name references in a SQL string."""
            return set(re.findall(r":([a-zA-Z_][a-zA-Z0-9_]*)", text))

        def _dim_expression(dim_key: str) -> str:
            """Return the SQL expression for a dimension key, supporting both 'sql' and 'expression' fields."""
            dim_cfg = cube.get("dimensions", {}).get(dim_key)
            if dim_cfg is None:
                return dim_key
            return str(dim_cfg.get("sql", dim_cfg.get("expression", dim_key)))

        def _meas_expression(meas_key: str) -> str | None:
            """Return the SQL expression for a measure key, supporting both 'sql' and 'expression' fields."""
            mdef = cube.get("measures", {}).get(meas_key)
            if mdef is None:
                return None
            expr = mdef.get("sql", mdef.get("expression"))
            return str(expr) if expr is not None else None

        def _replace_dimension_refs(expr: str) -> str:
            """Replace public dimension names in a SQL expression with their cube SQL expressions."""
            if not expr:
                return ""

            # Avoid rewriting inside string literals. This is intentionally a
            # lightweight SQL-aware pass, not a full SQL parser.
            parts = re.split(r"('(?:''|[^'])*')", expr)
            dimension_names = sorted(cube.get("dimensions", {}).keys(), key=len, reverse=True)
            for idx in range(0, len(parts), 2):
                part = parts[idx]
                for dim_name in dimension_names:
                    dim_expr = _dim_expression(dim_name)
                    pattern = rf"(?<![\w.]){re.escape(dim_name)}(?!\w)"
                    part = re.sub(pattern, dim_expr, part)
                parts[idx] = part
            return "".join(parts)

        def _cube_query_tool(  # noqa: PLR0917
            dimensions: str, measures: str, filter: str, res_filter: str, order_by: str, top: int, **kwargs
        ) -> str:
            """
            Generate a SQL query string for the cube using the specified dimensions and measures.

            Args:
                dimensions (str): Comma-separated dimension names (keys in cube['dimensions']).
                measures (str): Comma-separated measure names (keys in cube['measures']).
                filter (str): Pre-aggregation SQL filter expression using cube dimension names or source columns.
                res_filter (str): Post-aggregation SQL filter expression using selected result columns.
                order_by (str): Order SQL expressions on selected dimensions and measures.
                top (int): Filters the top N results.
                **kwargs: Custom parameter values (used for join materialization decisions).

            Returns:
                str: The generated SQL query.
            """
            dim_list_raw = [d.strip() for d in dimensions.split(",") if d.strip()]
            mes_list_raw = [m.strip() for m in measures.split(",") if m.strip()]

            dimensions_dict = cube.get("dimensions", {})
            unknown_dimensions = [d for d in dim_list_raw if d not in dimensions_dict]
            if unknown_dimensions:
                allowed = ", ".join(dimensions_dict.keys())
                invalid = ", ".join(unknown_dimensions)
                raise ValueError(f"Dimension '{invalid}' not found in cube '{name}'. Allowed dimensions: {allowed}")

            # Resolve dimension expressions; alias when expression differs from key
            dim_exprs = [_dim_expression(d) for d in dim_list_raw]
            dim_selects = []
            dim_group_by = []
            for key, dim_expr in zip(dim_list_raw, dim_exprs):
                dim_group_by.append(dim_expr)
                dim_selects.append(f"{dim_expr} AS {key}" if dim_expr != key else dim_expr)
            dim_list = ",\n  ".join(dim_selects)

            mes_lines = []
            for measure in mes_list_raw:
                meas_expr = _meas_expression(measure)
                if meas_expr is None:
                    raise ValueError(f"Measure '{measure}' not found in cube '{name}'.")
                mes_lines.append(f"{meas_expr} AS {measure}")
            meas_list = ",\n  ".join(mes_lines)

            pre_agg_filter = _replace_dimension_refs(filter or "")

            # TOP prefix — no trailing space when absent to avoid double-space
            top_prefix = f"TOP {top} " if top else ""
            dim_comma = ",\n  " if dim_list.strip() else ""
            where_filter_clause = f"WHERE {pre_agg_filter}" if pre_agg_filter else ""
            where_res_filter_clause = f"WHERE {res_filter}" if res_filter else ""
            order_clause = f"ORDER BY {order_by}" if order_by else ""
            group_by_clause = f"GROUP BY {', '.join(dim_group_by)}" if dim_group_by else ""

            # --- Join materialization ---
            joins = cube.get("joins", [])
            param_defs = cube.get("parameters", {})
            # Parameters that always have a value (have a default or were provided by caller)
            always_present_params = {
                p
                for p, cfg in param_defs.items()
                if "default" in cfg and _is_meaningful_yaml_param_value(cfg.get("default"))
            } | {p for p, value in kwargs.items() if _is_meaningful_yaml_param_value(value)}

            join_clauses = []
            for join in joins:
                join_name = join["name"]
                is_optional = join.get("optional", True)

                if not is_optional:
                    materialize = True
                else:
                    join_sql_text = join.get("sql", "")
                    join_on_text = _join_on(join)
                    # Materialize if any selected dimension references this join
                    dim_ref = any(f"{join_name}." in expr for expr in dim_exprs)
                    # Materialize if any selected measure references this join
                    meas_ref = any(f"{join_name}." in (_meas_expression(m) or "") for m in mes_list_raw)
                    # Materialize if filter references this join alias after dimension-name expansion
                    filter_ref = f"{join_name}." in pre_agg_filter
                    # Materialize if a parameter referenced by this join's sql/on is present
                    join_params = _extract_param_refs(join_sql_text) | _extract_param_refs(join_on_text)
                    param_trigger = bool(join_params & always_present_params)
                    materialize = dim_ref or meas_ref or filter_ref or param_trigger

                if materialize:
                    join_type = join.get("type", "inner").upper()
                    join_on = _join_on(join)
                    join_src = _source_clause(join.get("sql", ""), join_name)
                    join_clauses.append(f"{join_type} JOIN {join_src} ON {join_on}")

            # Build the FROM clause: base source then any materialised joins at the same
            # query level so join aliases are in scope for SELECT expressions and GROUP BY.
            base_src = _source_clause(cube["sql"], name)
            joins_sql = ("\n" + "\n".join(join_clauses)) if join_clauses else ""

            sql = (
                f"SELECT {top_prefix}* FROM\n"
                "(SELECT\n"
                f"  {dim_list}{dim_comma}"
                f"  {meas_list}\n"
                f"FROM {base_src}"
                f"{joins_sql}\n"
                f"{where_filter_clause}\n"
                f"{group_by_clause}\n"
                ") AS a\n"
                f"{where_res_filter_clause}\n"
                f"{order_clause}\n"
                ";"
            )
            return sql

        return _cube_query_tool

    def make_custom_cube_tool(name, cube):
        # Build allowed values and examples FIRST so we can use them in annotations
        dimensions_dict = cube.get("dimensions", {})
        measures_dict = cube.get("measures", {})

        # Build dimension list with descriptions
        dim_list = [f"{n}: {d.get('description', '')}" for n, d in dimensions_dict.items()]
        dim_names = list(dimensions_dict.keys())
        dimensions_desc = f"Comma-separated dimension names to group by. Allowed: {', '.join(dim_names)}"

        # Build measure list with descriptions
        meas_list = [f"{n}: {m.get('description', '')}" for n, m in measures_dict.items()]
        meas_names = list(measures_dict.keys())
        measures_desc = f"Comma-separated measure names to aggregate. Allowed: {', '.join(meas_names)}"

        # Build filter examples
        dim_examples = (
            [f"{d} {e}" for d, e in zip(dim_names[:2], ["= 'value'", "in ('X', 'Y', 'Z')"])] if dim_names else []
        )
        dim_example = " AND ".join(dim_examples) if dim_examples else "dimension_name = 'value'"
        filter_desc = f"Pre-aggregation filter expression. May reference cube dimensions even when they are not selected. Valid dimension names: [{', '.join(dim_names)}]. Example: {dim_example}"

        meas_examples = [f"{m} {e}" for m, e in zip(meas_names[:2], ["> 1000", "= 100"])] if meas_names else []
        meas_example = " AND ".join(meas_examples) if meas_examples else "measure_name > 1000"
        res_filter_desc = f"Post-aggregation result filter expression. Valid measure names: [{', '.join(meas_names)}]. Example: {meas_example}"

        # Build order example
        order_examples = [f"{d} {e}" for d, e in zip(dim_names[:2], ["ASC", "DESC"])] if dim_names else []
        order_example = ", ".join(order_examples) if order_examples else "dimension_name ASC"
        order_by_desc = f"Order expression on dimensions and measures. Example: {order_example}"

        # Now build custom parameters
        param_defs = cube.get("parameters", {})
        parameters = []
        required_custom_params = []
        for param_name, p in param_defs.items():
            param_description = p.get("description", "")
            type_hint_raw = p.get("type_hint", "str")
            type_hint = resolve_type_hint(type_hint_raw)  # Convert to actual type class
            default = _yaml_parameter_default(p)
            annotation = _yaml_parameter_annotation(type_hint, param_description, default)
            parameters.append(
                inspect.Parameter(
                    param_name, kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, default=default, annotation=annotation
                )
            )
            # Track required custom params for validation
            if default is inspect.Parameter.empty:
                required_custom_params.append(param_name)

        # Build the combined signature: fixed cube parameters + custom parameters
        # Fixed cube parameters with detailed annotated descriptions
        cube_params = [
            inspect.Parameter(
                "dimensions", kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Annotated[str, dimensions_desc]
            ),
            inspect.Parameter(
                "measures", kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Annotated[str, measures_desc]
            ),
            inspect.Parameter(
                "filter",
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default="",
                annotation=Annotated[str, filter_desc],
            ),
            inspect.Parameter(
                "res_filter",
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default="",
                annotation=Annotated[str, res_filter_desc],
            ),
            inspect.Parameter(
                "order_by",
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default="",
                annotation=Annotated[str, order_by_desc],
            ),
            inspect.Parameter(
                "top",
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=None,
                annotation=Annotated[int | None, "Limit the number of rows returned (positive integer)"],
            ),
        ]

        # Separate required and optional custom parameters
        all_params = cube_params + parameters
        required_params = [p for p in all_params if p.default is inspect.Parameter.empty]
        optional_params = [p for p in all_params if p.default is not inspect.Parameter.empty]

        # Combine: required first, then optional (Python requirement)
        sig = inspect.Signature(required_params + optional_params)

        # Debug: log the signature parameters
        logger.debug(f"Cube tool '{name}' signature parameters: {list(sig.parameters.keys())}")
        for param_name, param in sig.parameters.items():
            logger.debug(f"  {param_name}: annotation={param.annotation}, default={param.default}")

        # Create executor function that will be run in thread
        def executor(dimensions, measures, filter="", res_filter="", order_by="", top=None, **kwargs):  # noqa: PLR0917
            normalised_kwargs = _normalise_yaml_optional_params(param_defs, kwargs)
            # Validate custom parameters
            missing = [n for n in required_custom_params if n not in normalised_kwargs]
            if missing:
                raise ValueError(f"Missing required parameters: {missing}")

            sql_generator = generate_cube_query_tool(name, cube)
            sql = sql_generator(
                dimensions=dimensions,
                measures=measures,
                filter=filter,
                res_filter=res_filter,
                order_by=order_by,
                top=top,
                **normalised_kwargs,  # forwarded for join materialization decisions
            )

            # Bind any :param_name references in the generated SQL that the caller didn't
            # supply. This handles the case where an optional join was materialised (e.g.
            # because a dimension references it) but its parameter wasn't provided — the DB
            # sees NULL and any ":p IS NULL OR ..." condition in the ON/WHERE stays neutral.
            referenced_params = set(re.findall(r":([a-zA-Z_][a-zA-Z0-9_]*)", sql))
            bind_kwargs = {p: normalised_kwargs.get(p) for p in referenced_params}

            return execute_db_tool(
                td.handle_base_readQuery,
                sql=sql,
                tool_name=name,
                **bind_kwargs,
            )

        # Build detailed dimension and measure lists for docstring
        dim_lines = [f"\t\t- {item}" for item in dim_list]
        measure_lines = [f"\t\t- {item}" for item in meas_list]

        # Build custom parameters documentation
        custom_param_lines = []
        for param_name, p in param_defs.items():
            param_desc = p.get("description", "")
            type_hint_raw = p.get("type_hint", "str")
            type_hint = resolve_type_hint(type_hint_raw)
            param_type = type_hint.__name__ if hasattr(type_hint, "__name__") else str(type_hint_raw)
            is_required = _yaml_parameter_default(p) is inspect.Parameter.empty
            required_text = " (required)" if is_required else " (optional)"
            custom_param_lines.append(f"    * {param_name} ({param_type}){required_text}: {param_desc}")

        # Build custom parameters section if there are any
        custom_params_section = ""
        if custom_param_lines:
            custom_params_section = "\n" + chr(10).join(custom_param_lines) + "\n"

        # Build optional joins documentation
        joins_section = ""
        joins_def = cube.get("joins", [])
        if joins_def:
            join_lines = []
            for j in joins_def:
                optional_flag = "" if j.get("optional", True) else " (always joined)"
                # _join_on is not in scope here; replicate the YAML 1.1 bool-key logic inline
                j_on = j.get("on", j.get(True, ""))
                join_lines.append(f"\t\t- {j['name']} ({j.get('type', 'inner')} join){optional_flag}: {j_on}")
            joins_section = (
                "\nJoins (materialised on demand based on selected dimensions/measures/parameters):\n"
                + chr(10).join(join_lines)
                + "\n"
            )

        doc_string = f"""
{cube.get("description", "")}
This is an OLAP cube tool that presents selected measures at a specified level of aggregation and filtering.

Expected inputs:
    * dimensions (str): {dimensions_desc}
{chr(10).join(dim_lines)}

    * measures (str): {measures_desc}
{chr(10).join(measure_lines)}

    * filter (str): {filter_desc}
    * res_filter (str): {res_filter_desc}
    * order_by (str): {order_by_desc}
    * top (int): Limit the number of rows returned (positive integer)
{custom_params_section}{joins_section}
Returns:
    Query result as a formatted response.
        """

        tool_func = create_mcp_tool(
            executor_func=executor,
            signature=sig,
            validate_required=False,  # Validation happens inside executor for custom params
            tool_name="get_cube_" + name,
            tool_description=doc_string,
        )
        return mcp.tool(name=name, description=doc_string, annotations=_annotations_for(name))(tool_func)

    # Register custom objects
    custom_terms: list[tuple[str, Any, str]] = []
    for name, obj in custom_objects.items():
        obj_type = obj.get("type")

        # Handle custom query tools (from YAML)
        if obj_type == "tool" and any(re.match(pattern, name) for pattern in config.get("tool", [])):
            # Create handler function (like handle_* functions)
            handler = create_custom_query_handler(name, obj)

            # Register according to mode (same pattern as Python tools)
            if settings.progressive_disclosure:
                # Determine category from tool prefix
                category = name.split("_")[0] if "_" in name else "custom"
                context_catalog.register_tool(handler, category=category)
                logger.info(f"Registered custom YAML tool in catalog: {name} (category: {category})")
            else:
                # Static mode: wrap and register as MCP tool
                wrapped = make_tool_wrapper(handler)
                mcp.tool(name=name, description=wrapped.__doc__, annotations=_annotations_for(name))(wrapped)
                logger.info(f"Registered custom YAML tool as MCP tool: {name}")

        elif obj_type == "prompt" and any(re.match(pattern, name) for pattern in config.get("prompt", [])):
            fn = make_custom_prompt(name, obj["prompt"], obj.get("description", ""), obj.get("parameters", {}))
            globals()[name] = fn
            logger.info(f"Created prompt: {name}")

        elif obj_type == "cube" and any(re.match(pattern, name) for pattern in config.get("tool", [])):
            # TODO: Cube tools also need the same treatment for progressive disclosure
            # For now, keeping them as direct MCP tools (can be addressed later if needed)
            fn = make_custom_cube_tool(name, obj)
            globals()[name] = fn
            logger.info(f"Created cube: {name} (always as MCP tool)")

        elif obj_type == "glossary" and any(re.match(pattern, name) for pattern in config.get("resource", [])):
            custom_glossary = {k: v for k, v in obj.items() if k != "type"}
            logger.info(f"Added custom glossary entries for: {name}.")

        else:
            logger.info(
                f"Type {obj_type if obj_type else ''} for custom object {name} is {'unknown' if obj_type else 'undefined'}."
            )

        for section in ("measures", "dimensions"):
            if section in obj and any(re.match(pattern, name) for pattern in config.get("tool", [])):
                custom_terms.extend((term, details, name) for term, details in obj[section].items())

    def create_registry_handler(tool_name, tool_def):
        """
        Create a handler function for a registry tool (from database).

        This creates a handle_* style function that can be registered in the catalog
        or wrapped as an MCP tool, just like Python-defined tools.

        Returns: handler function with proper signature and metadata
        """

        description = tool_def.get("description", "")
        param_defs = tool_def.get("parameters", {})

        # Build docstring with parameters
        docstring_parts = [description]
        if param_defs:
            docstring_parts.append("\nArguments:")
            for param_name, p in sorted(param_defs.items(), key=lambda x: x[1].get("position", 0)):
                param_desc = p.get("description", "")
                docstring_parts.append(f"  {param_name} - {param_desc}")
        docstring_parts.append(f"\nRegistry tool: {tool_def['object_type']} {tool_def['db_object']}")
        docstring_parts.append("Note: Registry tools do not support the 'persist' parameter")

        # Add required 'conn' parameter at the beginning (for catalog compatibility)
        parameters = [inspect.Parameter("conn", kind=inspect.Parameter.POSITIONAL_OR_KEYWORD)]

        # Add tool_name parameter (internal, will be filtered out)
        parameters.append(inspect.Parameter("tool_name", kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None))

        # Add registry parameters - separate required and optional
        required_params = []
        optional_params = []

        for param_name, p in sorted(param_defs.items(), key=lambda x: x[1].get("position", 0)):
            param_description = p.get("description", "")
            type_hint = p.get("type_hint", str)
            annotation = Annotated[type_hint, param_description] if param_description else type_hint
            default = inspect.Parameter.empty if p.get("required", True) else p.get("default", None)

            param = inspect.Parameter(
                param_name, kind=inspect.Parameter.POSITIONAL_OR_KEYWORD, default=default, annotation=annotation
            )

            if default is inspect.Parameter.empty:
                required_params.append(param)
            else:
                optional_params.append(param)

        # Build signature: conn, required_params, tool_name (with default), optional_params
        sig = inspect.Signature([parameters[0]] + required_params + [parameters[1]] + optional_params)

        # Create the handler function (like handle_* functions)
        def handler(conn, tool_name=None, **kwargs):
            """Registry-defined database tool handler."""
            from teradata_mcp_server.tools.registry.registry_tools import (
                build_registry_sql_with_values,
                cast_parameters,
            )

            logger.info(f"[REGISTRY_HANDLER] Starting handler for tool '{tool_name}'")
            logger.info(f"[REGISTRY_HANDLER] Received kwargs: {kwargs}")

            # Extract tool parameters (excluding special params)
            # Note: persist is not supported for registry tools
            special_params = {"tool_name"}
            tool_params = {k: v for k, v in kwargs.items() if k not in special_params}
            logger.info(f"[REGISTRY_HANDLER] Tool params before casting: {tool_params}")

            # Cast parameters to their correct types based on tool definition
            # This ensures values are properly typed before formatting into SQL
            cast_params = cast_parameters(tool_params, tool_def)
            logger.info(f"[REGISTRY_HANDLER] Tool params after casting: {cast_params}")

            # Build SQL with values formatted as literals
            # This approach is necessary because SQLAlchemy parameter binding doesn't
            # preserve type information correctly with the Teradata driver
            sql = build_registry_sql_with_values(tool_def, cast_params)
            logger.info(f"[REGISTRY_HANDLER] Generated SQL: {sql}")

            # Execute the SQL without parameters (values already in SQL)
            # Note: persist=False for registry tools (not supported)
            return execute_db_tool(
                td.handle_base_readQuery,
                sql,  # SQL string with values already formatted
                tool_name=tool_name or tool_name,
                persist=False,  # Registry tools do not support persist
                # No **kwargs here - values are already in the SQL string
            )

        # Set metadata on the handler
        handler.__name__ = f"handle_{tool_name}"
        handler.__doc__ = "\n".join(docstring_parts)
        handler.__signature__ = sig

        return handler

    # Registry tools: Load tools from database registry incrementally
    registry_db = config.get("registry")

    def load_registry_tools(last_load_ts: str | None = None) -> str | None:
        """
        Load registry tools incrementally based on last load timestamp.

        Args:
            last_load_ts: Timestamp of last load (None for initial load)

        Returns:
            New timestamp to use as watermark for next refresh, or None if no tools loaded
        """
        if not registry_db:
            logger.debug("No database registry configured")
            return None

        tdconn_local = _state.tdconn
        if not getattr(tdconn_local, "engine", None):
            logger.warning("No database engine available - cannot load registry tools")
            return None

        if last_load_ts:
            logger.info(f"Loading registry tools from database '{registry_db}' (incremental since {last_load_ts})")
        else:
            logger.info(f"Loading registry tools from database '{registry_db}' (initial load)")

        try:
            from teradata_mcp_server.tools.registry import RegistryLoader

            loader = RegistryLoader(tdconn_local, registry_db, last_load_ts=last_load_ts)
            registry_tools, current_ts = loader.load_tools()

            if not registry_tools:
                # No new tools, but still return current timestamp for next refresh
                return current_ts

            logger.info(
                f"Found {len(registry_tools)} {'new/updated ' if last_load_ts else ''}tools in registry, registering..."
            )

            for tool_name, tool_def in registry_tools.items():
                logger.info(
                    f"[REGISTRY] Processing tool {tool_name} ({tool_def['object_type']} {tool_def['db_object']})"
                )

                # Create handler function (like handle_* functions)
                handler = create_registry_handler(tool_name, tool_def)

                # Register according to mode (SAME AS PYTHON/YAML TOOLS)
                if settings.progressive_disclosure:
                    # Determine category (could enhance registry to include category field)
                    category = "registry"
                    context_catalog.register_tool(handler, category=category)
                    logger.info(
                        f"[REGISTRY] Registered in catalog: {tool_name} (category: {category}, type: {tool_def['object_type']}, object: {tool_def['db_object']})"
                    )
                else:
                    # Static mode: wrap and register as MCP tool
                    wrapped = make_tool_wrapper(handler)
                    mcp.tool(name=tool_name, description=wrapped.__doc__, annotations=_annotations_for(tool_name))(
                        wrapped
                    )
                    logger.info(
                        f"[REGISTRY] Registered as MCP tool: {tool_name} (type: {tool_def['object_type']}, object: {tool_def['db_object']}, registered: {tool_def.get('registered_ts')})"
                    )

            logger.info(f"Successfully registered {len(registry_tools)} registry tools")

            return current_ts

        except Exception as e:
            logger.error(f"Failed to load registry tools: {e}", exc_info=True)
            return None

    # Set the registry load callback in middleware for on_initialize hook
    middleware.registry_load_callback = load_registry_tools

    # Enrich glossary
    for term, details, tool_name in custom_terms:
        term_key = term.strip()
        if term_key not in custom_glossary:
            custom_glossary[term_key] = {"definition": details.get("description"), "synonyms": [], "tools": [tool_name]}
        else:
            if "tools" not in custom_glossary[term_key]:
                custom_glossary[term_key]["tools"] = []
            if tool_name not in custom_glossary[term_key]["tools"]:
                custom_glossary[term_key]["tools"].append(tool_name)

    if custom_glossary:

        @mcp.resource("glossary://all")
        def get_glossary() -> dict[str, Any]:
            return custom_glossary

        @mcp.resource("glossary://definitions")
        def get_glossary_definitions() -> dict[str, Any]:
            return {term: details["definition"] for term, details in custom_glossary.items()}

        @mcp.resource("glossary://term/{term_name}")
        def get_glossary_term(term_name: str) -> dict[str, Any]:
            term: dict[str, Any] | None = custom_glossary.get(term_name)
            if term:
                return term
            else:
                return {"error": f"Glossary term not found: {term_name}"}

    # ── Graph Edge Contract Resource ──────────────────────────────────────
    # Always registered (static content, no YAML dependency).
    # AI agents retrieve this to understand the edge_repository schema
    # required by all graph_* tools.
    # ──────────────────────────────────────────────────────────────────────
    if any(re.match(pattern, "graph_edge_contract") for pattern in config.get("resource", [])):

        @mcp.resource("graph://edge-contract")
        def get_graph_edge_contract() -> str:
            """Return the Graph Edge Contract schema definition."""
            return GRAPH_EDGE_CONTRACT

        logger.info("Registered resource: graph_edge_contract")

    # ── Background Task Status Resource ──────────────────────────────────────
    # Allows clients to query progress and results of long-running tools
    # (e.g., tdml_* analytic functions submitted as background tasks).
    # ──────────────────────────────────────────────────────────────────────

    @mcp.resource("task://{task_id}")
    def get_task_status(task_id: str) -> str:
        """Get the status and result of a background task by ID.

        Args:
            task_id: UUID of the task to retrieve

        Returns:
            JSON string with task status, result (if completed), or error message
        """
        task = _state.task_manager.get_task(task_id)
        if not task:
            return json.dumps({"error": f"Task {task_id} not found"})

        response = {
            "id": task.id,
            "name": task.name,
            "status": task.status.value,
            "created_at": task.created_at,
            "completed_at": task.completed_at,
        }

        if task.result is not None:
            response["result"] = task.result
        if task.error:
            response["error"] = task.error

        return json.dumps(response)

    logger.info("Registered resource: task://{task_id} for background task status polling")

    # ── Argument Completion Handlers ──────────────────────────────────────
    # Provides dynamic suggestions for table_name and column_name parameters
    # across all tools. One handler covers all tools with these parameter names.
    # ──────────────────────────────────────────────────────────────────────
    from mcp_types import CompletionArgument, PromptReference, ResourceTemplateReference

    from teradata_mcp_server.tools.utils.completion import (
        fetch_column_completions,
        fetch_table_completions,
    )

    @mcp.completion
    async def complete_table_or_column(
        ref: PromptReference | ResourceTemplateReference, argument: CompletionArgument, ctx
    ) -> list[str]:
        """Provide table/column name completions from Teradata DBC views.

        Handles both table_name and column_name parameters across all tools.
        Results are limited to 50 matches; filters exclude system databases.
        """
        if argument.name not in ("table_name", "column_name"):
            return []

        prefix = (argument.value or "").strip()

        # Get the DB connection from context
        conn = None
        if _state.tdconn and getattr(_state.tdconn, "engine", None):
            conn = _state.tdconn.engine.raw_connection()

        try:
            if argument.name == "table_name":
                return await fetch_table_completions(prefix, conn)
            else:  # column_name
                return await fetch_column_completions(prefix, conn)
        finally:
            if conn:
                import contextlib

                with contextlib.suppress(Exception):
                    conn.close()

    logger.info("Registered completion handler: table_name, column_name")

    # ── Agent Skills (served as skill://<name>/... MCP resources) ──────────
    # Packaged skills ship under src/teradata_mcp_server/skills/; users can add
    # their own by placing skill folders under <config_dir>/skills/. A skill
    # name found in the config directory wins over a packaged skill of the
    # same name (see SkillsDirectoryProvider: first matching root wins).
    from fastmcp.server.providers.skills import SkillsDirectoryProvider

    skills_roots = []
    user_skills_dir = config_dir / "skills"
    if user_skills_dir.is_dir():
        skills_roots.append(user_skills_dir)

    packaged_skills_dir = Path(str(pkg_files("teradata_mcp_server").joinpath("skills")))
    if packaged_skills_dir.is_dir():
        skills_roots.append(packaged_skills_dir)

    if skills_roots:
        mcp.add_provider(SkillsDirectoryProvider(roots=skills_roots))
        logger.info(f"Registered skills provider with roots: {skills_roots}")

    # Return the configured app and some handles used by the entrypoint if needed
    return mcp, logger
