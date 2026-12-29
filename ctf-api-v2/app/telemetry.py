"""What the gate counts per instance. No addresses, bodies or query strings: only hashes, paths' cardinality and totals."""
KEEP = 7 * 24 * 3600


def key(instance_id):
    return f"arena:tel:{instance_id}"


async def read(redis, instance_id):
    base = key(instance_id)
    async with redis.pipeline() as pipe:
        pipe.hgetall(base)
        for part in ("minutes", "agents", "clients"):
            pipe.hgetall(f"{base}:{part}")
        pipe.pfcount(f"{base}:paths")
        totals, minutes, agents, clients, paths = await pipe.execute()
    numbers = lambda d: {k: int(v) for k, v in d.items()}  # noqa: E731
    minutes = dict(sorted(numbers(minutes).items()))
    return {"requests": int(totals.get("requests", 0)), "first_at": totals.get("first_at"), "last_at": totals.get("last_at"),
            "peak_per_minute": max(minutes.values(), default=0), "per_minute": minutes, "distinct_paths": paths, "agents": numbers(agents), "clients": numbers(clients)}
