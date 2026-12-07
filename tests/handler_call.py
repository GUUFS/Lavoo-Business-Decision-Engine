"""
Call a route handler from a test, whether it is `def` or `async def`.

Many handlers that only use the database were switched from `async def` to
`def` (December 2026) so they run on FastAPI's worker threads instead of
holding up every other request. Tests call them through run_handler(...),
which runs a coroutine and passes a plain value straight back.
"""
import asyncio


def run_handler(value):
    """The handler's answer: awaited if it is a coroutine, as it is otherwise."""
    return asyncio.run(value) if asyncio.iscoroutine(value) else value
