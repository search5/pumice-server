"""How many worker threads one vault's lock-taking work may hold at once.

Uploads, conditional deletes, restores, purges and the scan's save take the vault's path/vault
locks inside a worker thread. A thread waiting on a lock still holds its slot in the shared
default executor -- so a busy vault could fill it and stall every other vault. Each vault gets
SLOTS_PER_VAULT threads; further work for it waits here, in the event loop, holding no thread.
A slot is freed when its thread actually finishes -- not when a caller stops waiting (a cancelled
caller's thread runs on, and still counts).
"""

import asyncio
import contextvars
import functools

SLOTS_PER_VAULT = 2

_SLOTS: dict = {}  # (owner, vault) -> [asyncio.Semaphore, users]


def _release(key, entry) -> None:
    entry[0].release()
    entry[1] -= 1
    if entry[1] == 0 and _SLOTS.get(key) is entry:
        del _SLOTS[key]


async def run_for_vault(owner_username: str, vault_id: str, fn, *args, **kwargs):
    key = (owner_username, vault_id)
    entry = _SLOTS.get(key)
    if entry is None:
        entry = _SLOTS[key] = [asyncio.Semaphore(SLOTS_PER_VAULT), 0]
    entry[1] += 1
    try:
        await entry[0].acquire()
    except BaseException:
        entry[1] -= 1
        if entry[1] == 0 and _SLOTS.get(key) is entry:
            del _SLOTS[key]
        raise
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    try:
        future = loop.run_in_executor(None, functools.partial(ctx.run, fn, *args, **kwargs))
    except BaseException:
        _release(key, entry)
        raise
    future.add_done_callback(lambda _f: _release(key, entry))
    # Shielded: cancelling the caller doesn't cancel (or free the slot of) the running thread.
    return await asyncio.shield(future)
