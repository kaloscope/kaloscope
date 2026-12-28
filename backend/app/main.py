import asyncio
import logging
import multiprocessing
import os
from contextlib import suppress
from multiprocessing.managers import SyncManager
from pathlib import Path

import httpx
from curl_cffi import AsyncSession
from hishel import AsyncSqliteStorage
from hishel.httpx import AsyncCacheTransport
from sanic import Sanic
from sanic.log import Colors, logger
from tortoise import Tortoise
from tortoise.context import TortoiseContext
from tortoise.migrations.api import migrate

import app.routes as routes
from app.core.config import KaloscopeConfig
from app.core.constants import APP_NAME, URL_PREFIX
from app.core.cookiejar import SQLiteCookieJar
from app.core.dl.syncer import DLSyncer
from app.core.exceptions import error_handler
from app.core.flow.engine import FlowEngine
from app.core.http_cache import CacheOriginTransport, configure_request_cache
from app.core.logstream import (
    LOG_ACTIONS_CAPACITY,
    LOG_QUEUE_CAPACITY,
    LogCollector,
    create_log_snapshot,
    register_log_monitor,
    unregister_log_monitor,
)
from app.core.media.watcher import LibWatcher
from app.core.middleware import SessionHolder, on_request, on_response
from app.core.monkeypatch import apply_monkey_patches
from app.core.transcode.transcoder import shutdown_monitors
from app.mcp import close_mcp, start_mcp
from app.services.assistant_sessions import AssistantSessionService
from app.utils.crypto import load_key
from app.utils.importer import register_blueprints
from app.utils.json import dumps, loads

apply_monkey_patches()

# get the root path of the project
APP_PATH = Path(__file__).resolve().parent
ROOT_PATH = APP_PATH.parents[1]

# load the configuration file
app_config = KaloscopeConfig(
    APP_PATH / "config.toml",
    None if os.environ.get("CONTAINER") == "true" else ROOT_PATH,
)
tortoise_config = app_config.tortoise

# create the Sanic app
app = Sanic(APP_NAME, log_config=app_config.logging, dumps=dumps, loads=loads)
app_config.configure(app)
app.static("/", ROOT_PATH / "frontend/build", index="index.html")
app.register_middleware(on_request, "request")
app.register_middleware(on_response, "response")
app.error_handler.add(Exception, error_handler)
register_blueprints(app, routes, url_prefix=URL_PREFIX)


@app.main_process_start
async def main_process_start(app: Sanic):
    """Handle the main process startup event.

    Args:
        app: Application instance for the current process.
    """
    await init_shared_ctx(app)
    await init_workspace(app)
    await init_secret_key(app)
    await upgrade_db(app)
    await recover_assistant(app)
    await start_log_collector(app)


@app.before_server_start
async def before_server_start(app: Sanic):
    """Handle the worker process startup event.

    Args:
        app: Application instance for the current process.
    """
    app.loop.set_debug(False)
    await init_secret_key(app, create=False)
    await attach_log_monitor(app)
    await start_orm(app)
    await start_http_client(app)
    await start_flow_engine(app)
    await start_lib_watcher(app)
    await start_dl_syncer(app)
    await load_sessions(app)
    await start_mcp(app)


@app.before_server_stop
async def before_server_stop(app: Sanic):
    """Run worker cleanup once across repeated shutdown events.

    Sanic may retry shutdown while the previous listener is still pending after
    the event loop stops. Share its task so resources are not closed twice.

    Args:
        app: Application instance for the current process.
    """
    if not hasattr(app.ctx, "shutdown_task"):
        app.ctx.shutdown_task = asyncio.create_task(shutdown_worker(app))
    await asyncio.shield(app.ctx.shutdown_task)


async def shutdown_worker(app: Sanic):
    """Close worker resources in dependency order.

    Args:
        app: Application instance whose resources should be closed.
    """
    await close_mcp(app)
    await shutdown_monitors()
    await save_sessions(app)
    await close_dl_syncer(app)
    await close_lib_watcher(app)
    await close_flow_engine(app)
    await close_http_client(app)
    await close_orm(app)
    await detach_log_monitor(app)


@app.main_process_stop
async def main_process_stop(app: Sanic):
    """Handle the main process shutdown event.

    Args:
        app: Application instance for the current process.
    """
    await stop_log_collector(app)
    await close_shared_ctx(app)


async def init_shared_ctx(app: Sanic):
    """Initialize the shared context.

    See https://sanic.dev/en/guide/running/manager.html for more details.

    Args:
        app: Application receiving process-shared state.
    """
    shared = app.shared_ctx
    app.ctx.sync_manager = (sync_manager := multiprocessing.Manager())
    # shared online user sessions
    shared.sessions = sync_manager.dict()
    shared.sessions_lock = multiprocessing.Lock()
    shared.session_updates_lock = multiprocessing.Lock()
    # shared objects for the HTTP client
    shared.cookies = sync_manager.dict()
    shared.cookies_lock = multiprocessing.RLock()
    shared.csrf_tokens = sync_manager.dict()
    # shared objects for the flow engine
    shared.flow_lock = multiprocessing.Lock()
    shared.flow_events = multiprocessing.Queue()
    shared.flow_reload_flag = multiprocessing.Event()
    shared.flow_job_actions = sync_manager.dict()
    shared.flow_running_tasks = sync_manager.list()
    shared.repo_fetcher_flag = multiprocessing.Event()
    # shared objects for the media library watcher
    shared.lib_watcher_lock = multiprocessing.Lock()
    shared.lib_watcher_actions = sync_manager.dict()
    shared.lib_event_changes = sync_manager.dict()
    shared.lib_scanning_paths = sync_manager.list()
    shared.lib_observing_paths = sync_manager.list()
    # shared objects for the download synchronizer
    shared.dl_sync_fast = multiprocessing.Event()
    shared.dl_sync_requested = multiprocessing.Event()
    shared.dl_task_actions = sync_manager.dict()
    # shared objects for transcoding task monitoring
    shared.transcode_tasks = sync_manager.dict()
    shared.transcode_tasks_lock = multiprocessing.Lock()
    # shared objects for the real-time log monitor
    shared.log_queue = multiprocessing.Queue(maxsize=LOG_QUEUE_CAPACITY)
    shared.log_actions = multiprocessing.Queue(maxsize=LOG_ACTIONS_CAPACITY)
    shared.log_snapshot = sync_manager.dict({"value": create_log_snapshot()})
    shared.log_snapshot_revision = multiprocessing.Value("Q", 0)
    logger.debug(_msg(Colors.BLUE, "Shared context initialized:\n"), shared)


async def close_shared_ctx(app: Sanic):
    """Shutdown the shared context manager.

    Args:
        app: Application instance for the current process.
    """
    sync_manager: SyncManager = app.ctx.sync_manager
    sync_manager.shutdown()
    logger.debug(_msg(Colors.YELLOW, "Shared context manager shutdown."), _worker(app))


async def init_workspace(app: Sanic):
    """Initialize the workspace directories.

    Args:
        app: Application instance for the current process.
    """
    for path in app_config.workspace.values():
        Path(path).mkdir(parents=True, exist_ok=True)
    logger.debug(_msg(Colors.BLUE, "Workspace initialized:\n"), app_config.workspace)


async def init_secret_key(app: Sanic, *, create: bool = True):
    """Configure the secret key for the current process.

    Args:
        app: Application instance for the current process.
        create: Create a missing key by default; `False` only loads it.
    """
    app.ctx.secret_key = load_key(app_config, create=create)
    logger.debug(_msg(Colors.BLUE, "Secret key loaded."), _worker(app))


async def upgrade_db(app: Sanic):
    """Upgrade the database schema.

    See https://tortoise.github.io/migration.html for more details.

    Args:
        app: Application instance for the current process.
    """
    await migrate(config=tortoise_config)
    await Tortoise.close_connections()
    logger.debug(_msg(Colors.BLUE, "Database schema upgraded."), _worker(app))


async def recover_assistant(app: Sanic):
    """Interrupt assistant replies that the previous server process left running.

    Args:
        app: Application instance for the current process.
    """
    async with TortoiseContext() as context:
        await context.init(config=tortoise_config)
        await AssistantSessionService.recover_all()
    logger.debug(_msg(Colors.BLUE, "Assistant conversations recovered."), _worker(app))


async def start_log_collector(app: Sanic):
    """Start the silent main-process log collector.

    Args:
        app: Application instance for the current process.
    """
    try:
        log_collector = LogCollector(
            app.shared_ctx.log_queue,
            app.shared_ctx.log_actions,
            app.shared_ctx.log_snapshot,
            app.shared_ctx.log_snapshot_revision,
        )
        log_collector.start()
        app.ctx.log_collector = log_collector
    except Exception:
        pass


async def stop_log_collector(app: Sanic):
    """Stop the log collector and release its queue without diagnostics.

    Args:
        app: Application instance for the current process.
    """
    log_collector = getattr(app.ctx, "log_collector", None)
    if log_collector is not None:
        with suppress(Exception):
            log_collector.stop()
    for queue_name in ("log_queue", "log_actions"):
        shared_queue = getattr(app.shared_ctx, queue_name, None)
        if shared_queue is None:
            continue
        with suppress(Exception):
            shared_queue.close()
        with suppress(Exception):
            shared_queue.join_thread()


async def attach_log_monitor(app: Sanic):
    """Attach the silent log monitor to one worker.

    Args:
        app: Application instance for the current process.
    """
    with suppress(Exception):
        app.ctx.log_monitor = register_log_monitor(app.shared_ctx.log_queue)


async def detach_log_monitor(app: Sanic):
    """Remove log monitor installed by one worker.

    Args:
        app: Application instance for the current process.
    """
    log_monitor = getattr(app.ctx, "log_monitor", None)
    with suppress(Exception):
        unregister_log_monitor(log_monitor)


async def start_orm(app: Sanic):
    """Initialize the Tortoise ORM.

    See https://tortoise.github.io/examples/sanic.html for more details.

    Args:
        app: Application instance for the current process.
    """
    if app.debug:
        # enable debug logging for Tortoise ORM
        logging.getLogger("tortoise").setLevel(logging.DEBUG)
        db_client_logger = logging.getLogger("tortoise.db_client")
        db_client_logger.setLevel(logging.DEBUG)
        # suppress noisy SQL statements (INSERT/UPDATE on large tables, etc.)
        sql_noise = [
            'INSERT INTO "flow_log"',
        ]
        db_client_logger.addFilter(
            lambda r: not any(r.getMessage().startswith(s) for s in sql_noise)
        )
    await Tortoise.init(tortoise_config, _enable_global_fallback=True)
    logger.debug(_msg(Colors.BLUE, "Tortoise ORM initialized."), _worker(app))


async def close_orm(app: Sanic):
    """Close the Tortoise ORM connections.

    Args:
        app: Application instance for the current process.
    """
    await Tortoise.close_connections()
    logger.debug(_msg(Colors.YELLOW, "Tortoise ORM closed."), _worker(app))


async def start_http_client(app: Sanic):
    """Initialize the HTTP client.

    See https://www.python-httpx.org/async/ for more details.

    Args:
        app: Application instance for the current process.
    """
    if app.debug:
        # enable debug logging for HTTPX
        logging.getLogger("httpx").setLevel(logging.DEBUG)
        logging.getLogger("httpcore").setLevel(logging.DEBUG)
    app.ctx.cookies = SQLiteCookieJar(app)
    await app.ctx.cookies.load()
    # initialize the HTTPX client
    app.ctx.httpx = httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        cookies=app.ctx.cookies,
        event_hooks={"request": [configure_request_cache]},
        transport=AsyncCacheTransport(
            next_transport=CacheOriginTransport(http2=True),
            rfc=True,
            storage=_http_cache_storage(app),
        ),
    )
    # initialize the curl_cffi client
    app.ctx.curl_cffi = AsyncSession(
        allow_redirects=True,
        cookies=app.ctx.cookies,
        trust_env=False,
    )
    logger.debug(_msg(Colors.BLUE, "HTTP client initialized."), _worker(app))


async def close_http_client(app: Sanic):
    """Close the HTTP client.

    Args:
        app: Application instance for the current process.
    """
    httpx_client: httpx.AsyncClient = app.ctx.httpx
    await httpx_client.aclose()
    curl_client: AsyncSession = app.ctx.curl_cffi
    await curl_client.close()
    cookies: SQLiteCookieJar = app.ctx.cookies
    await cookies.save()
    logger.debug(_msg(Colors.YELLOW, "HTTP client closed."), _worker(app))


async def start_flow_engine(app: Sanic):
    """Start the flow engine.

    Args:
        app: Application instance for the current process.
    """
    app.ctx.flow_engine = FlowEngine(app)
    await app.ctx.flow_engine.start()
    logger.debug(_msg(Colors.BLUE, "Flow engine started."), _worker(app))


async def close_flow_engine(app: Sanic):
    """Shutdown the flow engine.

    Args:
        app: Application instance for the current process.
    """
    engine: FlowEngine = app.ctx.flow_engine
    await engine.shutdown()
    logger.debug(_msg(Colors.YELLOW, "Flow engine shutdown."), _worker(app))


async def start_lib_watcher(app: Sanic):
    """Start the media library watcher.

    Args:
        app: Application instance for the current process.
    """
    app.ctx.lib_watcher = LibWatcher(app)
    await app.ctx.lib_watcher.start()
    logger.debug(_msg(Colors.BLUE, "Media library watcher started."), _worker(app))


async def close_lib_watcher(app: Sanic):
    """Shutdown the media library watcher.

    Args:
        app: Application instance for the current process.
    """
    watcher: LibWatcher = app.ctx.lib_watcher
    await watcher.shutdown()
    logger.debug(_msg(Colors.YELLOW, "Media library watcher shutdown."), _worker(app))


async def start_dl_syncer(app: Sanic):
    """Start the download synchronizer.

    Args:
        app: Application instance for the current process.
    """
    app.ctx.dl_syncer = DLSyncer(app)
    await app.ctx.dl_syncer.start()
    logger.debug(_msg(Colors.BLUE, "Download synchronizer started."), _worker(app))


async def close_dl_syncer(app: Sanic):
    """Shutdown the download synchronizer.

    Args:
        app: Application instance for the current process.
    """
    syncer: DLSyncer = app.ctx.dl_syncer
    await syncer.shutdown()
    logger.debug(_msg(Colors.YELLOW, "Download synchronizer shutdown."), _worker(app))


async def load_sessions(app: Sanic):
    """Load user sessions from the database.

    Args:
        app: Application instance for the current process.
    """
    app.ctx.sessions = SessionHolder(app)
    await app.ctx.sessions.load()
    logger.debug(_msg(Colors.BLUE, "User sessions loaded."), _worker(app))


async def save_sessions(app: Sanic):
    """Save user sessions to the database.

    Args:
        app: Application instance for the current process.
    """
    sessions: SessionHolder = app.ctx.sessions
    await sessions.save()
    logger.debug(_msg(Colors.YELLOW, "User sessions saved."), _worker(app))


def _msg(color: str, text: str) -> str:
    """Generate a formatted log message.

    Args:
        color: Color of the message.
        text: Text of the message.

    Returns:
        Formatted log message.
    """
    return f"{color}{text} {Colors.BOLD}{Colors.SANIC}[%s]{Colors.END}"


def _worker(app: Sanic) -> str:
    """Get worker name.

    Args:
        app: The Sanic application instance.

    Returns:
        Worker name.
    """
    return app.m.name if hasattr(app, "m") else "main"


def _http_cache_storage(app: Sanic) -> AsyncSqliteStorage:
    """Use Hishel's default database filename in a worker-specific directory.

    Args:
        app: The Sanic application instance.

    Returns:
        HTTP cache storage for this worker.
    """
    storage = AsyncSqliteStorage()
    directory = Path(app_config.get_workspace("cache")) / _worker(app)
    storage.database_path = directory / storage.database_path.name
    return storage
