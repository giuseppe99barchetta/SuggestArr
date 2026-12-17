"""Flask's ASGI adapter with isolated server response callbacks and concurrent requests."""

import asyncio
import contextvars

from asgiref.sync import sync_to_async
from asgiref.wsgi import WsgiToAsgi, WsgiToAsgiInstance


class _ConcurrentWsgiToAsgiInstance(WsgiToAsgiInstance):
    """Run each request in a worker thread instead of all of them on one thread.

    asgiref's default is thread-sensitive: every WSGI request runs on the same thread, so one slow
    request (a job run with "Run now", a dry run, an AI Search waiting on a provider) stalls every
    page until it finishes. Flask handles concurrent requests (its dev server is threaded), database
    connections are opened per operation, and shared caches are locked.
    """

    run_wsgi_app = sync_to_async(WsgiToAsgiInstance.__dict__['run_wsgi_app'].func, thread_sensitive=False)


class ContextSafeWsgiToAsgi(WsgiToAsgi):
    """Keep AsyncToSync's temporary executor out of server callbacks.

    Uvicorn can start a pipelined request inside ``send``. Running that
    callback in the WSGI bridge's context lets the next request inherit a
    CurrentThreadExecutor that quits as soon as the previous send returns.
    Use the original ASGI context for server callbacks instead.
    """

    async def __call__(self, scope, receive, send):
        server_context = contextvars.copy_context()

        async def server_send(message):
            await asyncio.create_task(send(message), context=server_context.copy())

        await _ConcurrentWsgiToAsgiInstance(self.wsgi_application, self.duplicate_header_limit)(
            scope, receive, server_send)
