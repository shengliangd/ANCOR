"""Standalone ANCOR Web Workbench server (``ancor web``).

Serves the interactive ANCOR Web UI (``ancor/web/dist/``), REST/SSE APIs,
in-process Streamable HTTP MCP (``/mcp/web_interactor``), and Warm SessionPool.
"""
from __future__ import annotations

import asyncio
import html
import secrets
from urllib.parse import parse_qs
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import AncorConfig, load_config
from .core_api import AncorCore
from .mcp_server import create_mcp_http_app
from .visualizer import render_html
from .web import SessionPool, create_web_router


def create_serve_app(
    config: AncorConfig | None = None,
    *,
    store_path: str | Path | None = None,
    web_base_url: str | None = None,
) -> FastAPI:
    cfg = config or load_config(store_path_override=store_path)

    core = AncorCore(cfg)
    session_pool = SessionPool()
    shutdown_event = asyncio.Event()
    mcp_http_app, mcp_session_manager = create_mcp_http_app(
        role='web_interactor', config=cfg, core=core,
    )
    mcp_url = (
        f"{web_base_url.rstrip('/')}/mcp/web_interactor/"
        if (web_base_url and mcp_http_app is not None)
        else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if mcp_session_manager is not None:
            async with mcp_session_manager.run():
                try:
                    yield
                finally:
                    shutdown_event.set()
                    await session_pool.close_all()
        else:
            try:
                yield
            finally:
                shutdown_event.set()
                await session_pool.close_all()

    app = FastAPI(title='ANCOR Web Workbench', version='3.1.0', lifespan=lifespan)
    review_tokens: dict[str, str] = {}

    @app.get('/review/signals/{proposal_id}', response_class=HTMLResponse)
    def review_signal(proposal_id: str):
        try:
            proposal = core.store.get_signal_proposal(proposal_id)
        except KeyError:
            raise HTTPException(status_code=404, detail='Signal proposal not found')
        token = review_tokens.setdefault(proposal_id, secrets.token_urlsafe(32))
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>确认发送提醒</title>'
            '<main><h1>确认发送提醒</h1><pre style="white-space:pre-wrap">'
            + html.escape(proposal['text']) + '</pre><form method="post">'
            + '<input type="hidden" name="token" value="' + token + '">'
            + '<button type="submit">确认发送</button></form><a href="/">暂不发送，返回工作台</a></main></html>',
            headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'},
        )

    @app.post('/review/signals/{proposal_id}', response_class=HTMLResponse)
    async def confirm_signal(proposal_id: str, request: Request):
        submitted = parse_qs((await request.body()).decode()).get('token', [''])[0]
        expected = review_tokens.get(proposal_id)
        if not expected or not secrets.compare_digest(expected, submitted):
            raise HTTPException(status_code=403, detail='Reload the confirmation page')
        core.store.confirm_signal(proposal_id, 'web-user:signal:' + proposal_id)
        return HTMLResponse('<meta charset="utf-8"><p>提醒已发送。</p><a href="/">返回工作台</a>')

    if mcp_http_app is not None:
        app.mount('/mcp/web_interactor', mcp_http_app)

    # Interactive Web Workbench API (/api/web/...)
    app.include_router(
        create_web_router(
            cfg,
            core=core,
            mcp_url=mcp_url,
            session_pool=session_pool,
            shutdown_event=shutdown_event,
        ),
        prefix='/api/web',
    )

    pkg_dir = Path(__file__).resolve().parent
    web_dist_dir = pkg_dir / 'web' / 'dist'
    web_index = web_dist_dir / 'index.html'
    brand_dir = pkg_dir / 'assets' / 'brand'
    favicon_path = brand_dir / 'ancor-favicon.svg'

    @app.get('/favicon.ico')
    @app.get('/favicon.svg')
    def favicon():
        if favicon_path.is_file():
            return FileResponse(favicon_path, media_type='image/svg+xml')
        return Response(status_code=404)

    @app.get('/manifest.webmanifest')
    def web_manifest():
        manifest_path = web_dist_dir / 'manifest.webmanifest'
        if manifest_path.is_file():
            return FileResponse(manifest_path, media_type='application/manifest+json')
        return Response(status_code=404)

    @app.get('/snapshot', response_class=HTMLResponse)
    def static_snapshot():
        if cfg.store_path.exists():
            return HTMLResponse(render_html(str(cfg.store_path)))
        return HTMLResponse('No store found yet.', status_code=404)

    @app.get('/', response_class=HTMLResponse)
    def index():
        if web_index.is_file():
            return FileResponse(web_index, media_type='text/html')
        if cfg.store_path.exists():
            return HTMLResponse(render_html(str(cfg.store_path)))
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<title>ANCOR</title><link rel="icon" type="image/svg+xml" href="/favicon.svg">'
            '<style>body{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;'
            'justify-content:center;background:#0b121b;color:#f2ede0;font-family:system-ui,sans-serif;}'
            'img{width:280px;max-width:80vw;margin-bottom:16px;}code{background:#172436;padding:2px 6px;border-radius:4px;}</style>'
            '</head><body><img src="/brand/ancor-logo-dark.svg" alt="ANCOR">'
            '<p>Web UI bundle not built yet. Run <code>npm run build</code> in <code>web/</code>.</p></body></html>'
        )

    if brand_dir.exists():
        app.mount('/brand', StaticFiles(directory=str(brand_dir)), name='ancor-brand')
    if (web_dist_dir / 'assets').exists():
        app.mount('/assets', StaticFiles(directory=str(web_dist_dir / 'assets')), name='ancor-web-assets')

    return app


def _maybe_prompt_start_daemon(cfg: AncorConfig) -> None:
    import sys
    from .daemon import daemon_status, start_daemon_background

    st = daemon_status(cfg)
    if st.get('running'):
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Note: ancor daemon is not running (run 'ancor daemon start' to enable background scheduling).")
        return
    try:
        answer = input('ANCOR daemon 未在运行（不启动则新需求不会被后台调度执行）。是否顺便在后台启动？[Y/n]: ').strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if answer in {'', 'y', 'yes'}:
        res = start_daemon_background(cfg)
        if res.get('started') or res.get('already_running'):
            print(f"✓ ancor daemon 已在后台运行 (PID {res.get('pid')})")
        else:
            print(f"⚠ 启动 ancor daemon 失败：{res.get('error') or res}")


def run_serve(
    *,
    host: str = '127.0.0.1',
    port: int = 8765,
    config_path: str | Path | None = None,
    store_path: str | Path | None = None,
) -> None:
    import uvicorn
    cfg = load_config(config_path, store_path_override=store_path)
    _maybe_prompt_start_daemon(cfg)
    connect_host = '127.0.0.1' if host in {'0.0.0.0', '::', ''} else host
    app = create_serve_app(cfg, web_base_url=f'http://{connect_host}:{port}')
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level='info',
        timeout_graceful_shutdown=1,
    )
