#!/usr/bin/env python3
"""
Modal Labs deployment for Maya MCP
"""

import modal
import os
import time
import threading

# Create Modal app
app = modal.App("maya-mcp")

# Define persistent storage for Memvid files
storage = modal.Volume.from_name("maya-storage", create_if_missing=True)

# Define distributed state for user sessions
app_state = modal.Dict.from_name("maya-app-state", create_if_missing=True)

# Directory where the project checkout is copied into the container image
APP_DIR = "/app"

# Define the container image with all dependencies and install the package
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libgl1", "libglib2.0-0", "libsm6", "libxext6", "libxrender-dev", "libgomp1", "nodejs", "npm")
    .pip_install_from_requirements("requirements.txt")
    # Add the project and install it so absolute imports work without sys.path hacks
    .add_local_dir(".", APP_DIR, copy=True)
    .run_commands("cd /app/frontend && npm install && npm run build")
    .pip_install("/app")
)

# Optionally stage raw source for debugging/reference to avoid bloating the image by default
_stage_debug = os.getenv("STAGE_DEBUG_SOURCE") or os.getenv("DEBUG")
if (_stage_debug or "").strip().lower() in {"1", "true", "yes", "on"}:
    image = image.add_local_dir("src", "/root/src")
# Resource configuration (configurable via environment variables)
# Note: MODAL_MAX_CONTAINERS is read from the host environment at deploy time
# and passed as a static value to the @app.function decorator. 
# Changing runtime env vars or dashboard settings will not affect this limit.
MEMORY_MB = int(os.environ.get("MODAL_MEMORY_MB", "4096"))
MODAL_MAX_CONTAINERS = int(os.environ.get("MODAL_MAX_CONTAINERS", "3"))

if MEMORY_MB <= 0:
    raise ValueError(f"MODAL_MEMORY_MB must be positive, got {MEMORY_MB}")
if MODAL_MAX_CONTAINERS <= 0:
    raise ValueError(f"MODAL_MAX_CONTAINERS must be positive, got {MODAL_MAX_CONTAINERS}")

# Keep a constant number of secrets at deploy time and container startup.
# Modal rejects a function whose local/remote dependency lists differ, so the
# host-env overrides secret is always included even when empty; a conditional
# extra secret diverges once `maya-secrets` injects env vars into the container.
REQUIRED_KEYS = ["GCP_PROJECT", "GCP_LOCATION", "GEMINI_TIER", "CARTESIA_API_KEY", "MAYA_MASTER_KEY"]
overrides = {}
for key in REQUIRED_KEYS:
    val = os.environ.get(key)
    if val and val.strip():
        overrides[key] = val.strip()

maya_secrets_list = [
    modal.Secret.from_name("maya-secrets"),
    modal.Secret.from_dict(overrides),
]


@app.function(
    image=image,
    secrets=maya_secrets_list,
    volumes={"/root/assets": storage},
    scaledown_window=300,
    timeout=600,
    memory=MEMORY_MB,
    max_containers=MODAL_MAX_CONTAINERS,  # Static deployment-time limit
)
@modal.asgi_app()
def serve_maya():
    """Serve Maya's Phaser 4 SPA and REST/SSE API on Modal"""
    import os
    import sys

    # Access the distributed app state
    # Note: modal.Dict objects are available as global variables in the function scope if defined in the app
    # but strictly speaking we access the one attached to the app or defined globally.
    # In Modal, globals defined in the module are accessible.
    state_store = app_state

    # App modules use relative imports that assume the `src.*` package namespace,
    # while pyproject installs flat top-level packages. Bootstrap the copied
    # checkout root so src.* resolves consistently inside the container.
    if APP_DIR not in sys.path:
        sys.path.insert(0, APP_DIR)

    from src.config.logging_config import setup_logging
    from src.utils.state_manager import initialize_state
    # Setup logging
    logger = setup_logging()
    logger.info("Starting Maya on Modal Labs...")

    # Log configured resources for observability
    logger.info(f"Configured resources: MEMORY_MB={MEMORY_MB}, MODAL_MAX_CONTAINERS={MODAL_MAX_CONTAINERS}")

    # Read container memory usage from cgroups (v2 or v1) for monitoring
    def _read_cgroup_memory():
        try:
            # Current usage
            current = None
            for p in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
                if os.path.exists(p):
                    with open(p, "r") as f:
                        current = int(f.read().strip())
                    break
            # Memory limit
            limit = None
            for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
                if os.path.exists(p):
                    with open(p, "r") as f:
                        raw = f.read().strip()
                        if raw != "max":
                            limit = int(raw)
                    break
            return current, limit
        except Exception:
            logger.debug("Failed to read cgroup memory", exc_info=True)
            return None, None


    cur, lim = _read_cgroup_memory()
    if cur is not None:
        cur_mb = cur / (1024 * 1024)
        if lim:
            lim_mb = lim / (1024 * 1024)
            logger.info(f"Container memory usage at start: {cur_mb:.1f} MB / {lim_mb:.1f} MB")
        else:
            logger.info(f"Container memory usage at start: {cur_mb:.1f} MB (no cgroup limit detected)")



    # Configure 100% GCP Vertex AI Mode
    gcp_project = (os.getenv("GCP_PROJECT") or os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    if gcp_project:
        logger.info(f"Initialized GCP Vertex AI Mode for project: {gcp_project}")
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "true"
        os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "true"
        os.environ["GEMINI_TIER"] = "paid"
    else:
        logger.warning("GCP_PROJECT not configured in Modal environment")

    # Initialize state
    initialize_state()

    # Resolve singletons once during module init
    try:
        from src.utils.session_manager import get_session_manager
        from src.utils.memory_monitor import get_memory_monitor
        session_manager = get_session_manager()
        memory_monitor = get_memory_monitor()
    except Exception as e:
        logger.error(f"Failed to initialize monitors: {e}")
        session_manager = None
        memory_monitor = None

    # Initialize session manager and start background cleanup
    cleanup_thread = None
    stop_event = threading.Event()

    try:
        from src.utils.session_manager import cleanup_expired_sessions_background
        cleanup_thread = cleanup_expired_sessions_background(
            interval_seconds=300, stop_event=stop_event, session_manager=session_manager
        )
        logger.info("Session manager initialized with background cleanup")

        # Store thread reference for shutdown
        cleanup_thread_ref = [cleanup_thread]
    except Exception as e:
        logger.warning(f"Failed to initialize session manager: {e}")
        cleanup_thread = None

    # NOTE: LLM and TTS are NOT initialised here (BYOK mode).
    # Per-session clients are lazily created via src/llm/session_registry.

    # ASGI app setup for Modal
    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse
    from contextlib import asynccontextmanager
    
    # Track process start time for uptime metric
    START_TIME = time.time()
    
    # Shutdown hook for graceful cleanup
    def shutdown_cleanup_thread():
        """Gracefully stop the cleanup thread."""
        if cleanup_thread_ref[0]:
            stop_event.set()  # Signal thread to stop
            cleanup_thread_ref[0].join(timeout=5.0)  # Wait for graceful shutdown
            cleanup_thread_ref[0] = None

    @asynccontextmanager
    async def app_lifespan(app: FastAPI):
        yield
        shutdown_cleanup_thread()

    web_app = FastAPI(
        title="MayaMCP Backend API",
        description="FastAPI backend for MayaMCP AI Bartender",
        lifespan=app_lifespan
    )
    web_app.state.session_store = state_store

    from src.routers import chat_router, chips_router, payments_router, session_router
    web_app.include_router(chat_router, prefix="/api/v1")
    web_app.include_router(chips_router, prefix="/api/v1")
    web_app.include_router(payments_router, prefix="/api/v1")
    web_app.include_router(session_router, prefix="/api/v1")

    web_app.include_router(chat_router, prefix="/api")
    web_app.include_router(chips_router, prefix="/api")
    web_app.include_router(payments_router, prefix="/api")
    web_app.include_router(session_router, prefix="/api")

    @web_app.get("/healthz")
    def healthz():
        # Check critical dependencies
        checks = []
        
        # Memory health check
        try:
            from src.utils.memory_monitor import check_memory_health
            memory_healthy = check_memory_health()
            if not memory_healthy:
                checks.append("Container memory pressure detected")
        except Exception as e:
            logger.warning(f"Memory health check failed: {e}")
        
        if checks:
            return PlainTextResponse(
                f"unhealthy: {', '.join(checks)}",
                status_code=503,
                media_type="text/plain",
            )
        return PlainTextResponse("ok", media_type="text/plain")

    # Mount static Phaser 4 frontend if compiled Vite dist exists on Modal container
    frontend_dist = os.path.join(APP_DIR, "frontend", "dist")
    if not os.path.exists(frontend_dist):
        frontend_dist = os.path.join(os.path.dirname(__file__), "frontend", "dist")

    if os.path.exists(frontend_dist):
        from fastapi.staticfiles import StaticFiles
        logger.info(f"Mounting static Phaser 4 HTML5 SPA from {frontend_dist}")
        web_app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="static")
        return web_app
    else:
        raise RuntimeError(
            "frontend/dist not found. Build it before deploying: "
            "cd frontend && npm install && npm run build"
        )

@app.local_entrypoint()
def main():
    """Local testing entrypoint"""
    print("🍹 Maya MCP deployed to Modal Labs!")
    print("🎬 Video memory will build automatically on first request")
    print("🚀 Access your app at the URL Modal provides")

if __name__ == "__main__":
    main()