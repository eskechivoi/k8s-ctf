"""Checks an instance from where players come in, before telling them it is ready.

A container that answers inside its pod may still be unreachable for some seconds: Traefik, the node ports and
the network policies learn about it each at their own pace.
"""
import asyncio
import secrets

import httpx

from .gate import PROBE_HEADER, probe_key

ROUNDS = 2  # with several Traefiks, one good answer says little


class Reach:
    def __init__(self, config, redis):
        self.config, self.redis = config, redis
        self.base = config.ingress_address or f"{config.instance_scheme}://traefik.{config.ingress_namespace}.svc.cluster.local"
        # The certificate is for players, who ask by its name; here only the way in matters.
        self.http = httpx.AsyncClient(verify=False, timeout=3, trust_env=False, limits=httpx.Limits(max_connections=50, max_keepalive_connections=0))

    async def close(self):
        await self.http.aclose()

    async def answers(self, instance_id, endpoints, nodes):
        """Nothing is asked of a UDP port: silence is also what an open one answers to a stranger."""
        checks = [self._web(instance_id, e["host"]) if e["protocol"] == "http" else self._port(node, e["port"])
                  for e in endpoints if e["protocol"] != "udp" for node in (nodes if e["protocol"] == "tcp" else [None]) for _ in range(ROUNDS)]
        return all(await asyncio.gather(*checks))

    async def _web(self, instance_id, host):
        nonce = secrets.token_hex(16)
        try:
            await self.redis.set(probe_key(nonce), instance_id, ex=15)
            r = await self.http.head(self.base, headers={"Host": host, PROBE_HEADER: nonce, "User-Agent": "arena"}, extensions={"sni_hostname": host})
        except Exception:
            return False
        return r.status_code not in (502, 503, 504)

    @staticmethod
    async def _port(address, port):
        try:
            async with asyncio.timeout(2):
                _, writer = await asyncio.open_connection(address, port)
            writer.close()
            return True
        except (OSError, TimeoutError):
            return False
