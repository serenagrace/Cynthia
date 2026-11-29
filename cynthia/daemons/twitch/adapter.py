"""Plain operation routing for Discord adapters, never a service facade."""


async def request(client, peer, operation, timeout=30, **kwargs):
    return await client.dman.request(peer, operation, timeout=timeout, **kwargs)
