"""Asked by Traefik before every request to an instance, and landing page of the wildcard domain.

It must be fast and must never be the reason a challenge is down: without Valkey, everything passes.
"""
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import time
from urllib.parse import parse_qs

from redis.asyncio import Redis

from . import telemetry
from .config import Config
from .pages import render

log = logging.getLogger("arena.gate")
MAX_AGENTS, MAX_CLIENTS = 60, 300  # an attacker chooses these values: keep the hashes bounded
OTHERS = "otros"
PROBE_HEADER = "x-arena-probe"


def probe_key(nonce):
    """Good for one request, so whoever reads it inside a challenge gains nothing."""
    return f"arena:probe:{nonce}"


COUNT = """
local state = redis.call('GET', KEYS[1])
if state == 'gone' then return 'gone' end
if state then
  local bar = string.find(state, '|', 1, true)
  local status = string.sub(state, 1, bar - 1)
  if tonumber(string.sub(state, bar + 1)) <= tonumber(ARGV[7]) or status == 'stopping' then return 'gone' end
  if status ~= 'ready' then return status end
end
local function count(key, field, limit)
  if redis.call('HEXISTS', key, field) == 0 and redis.call('HLEN', key) >= limit then field = ARGV[8] end
  if redis.call('HINCRBY', key, field, 1) == 1 then redis.call('EXPIRE', key, ARGV[9]) end
end
if redis.call('HINCRBY', KEYS[3], 'requests', 1) == 1 then
  redis.call('HSET', KEYS[3], 'first_at', ARGV[1])
  redis.call('EXPIRE', KEYS[3], ARGV[9])
end
redis.call('HSET', KEYS[3], 'last_at', ARGV[1])
count(KEYS[4], ARGV[2], 3000)
count(KEYS[5], ARGV[3], 60)
count(KEYS[6], ARGV[4], 300)
if redis.call('PFADD', KEYS[7], ARGV[5]) == 1 then redis.call('EXPIRE', KEYS[7], ARGV[9]) end
local used = redis.call('INCR', KEYS[2])
if used == 1 then redis.call('EXPIRE', KEYS[2], 90) end
if used > tonumber(ARGV[6]) then return 'limited' end
return 'ok'
""".replace("ARGV[3], 60", f"ARGV[3], {MAX_AGENTS}").replace("ARGV[4], 300", f"ARGV[4], {MAX_CLIENTS}")


class Gate:
    def __init__(self, config, redis, ctf_url):
        self.config, self.redis = config, redis
        self.count, self.pages = redis.register_script(COUNT), render(ctf_url)
        self.salt = (config.ip_hash_salt or secrets.token_hex(16)).encode()
        self.pattern = re.compile(rf"(?P<id>[a-z][a-z0-9]{{11}})(?:-[a-z0-9-]+)?\.{re.escape(config.instance_domain)}\Z")
        self.silent_until = 0.0
        if not config.ip_hash_salt:
            log.warning("IP_HASH_SALT is empty: the hashes of the addresses will not match between replicas")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.shutdown":
                    await self.redis.aclose()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        if scope["type"] != "http":
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get("host", "").rsplit(":", 1)[0].lower()
        if host.endswith("." + self.config.instance_domain):  # a visitor, whatever the path says
            name = await self.landing(host)
        elif scope["path"] == "/check":
            name = await self.check(parse_qs(scope["query_string"].decode("latin-1")).get("i", [""])[0], headers)
        elif scope["path"] == "/healthz":
            return await self.reply(send, 200, {"content-type": "application/json"}, b'{"ok":true}')
        else:
            name = "gone"
        if name in ("ok", None):
            return await self.reply(send, 200, {}, b"")
        status, extra, page, plain = self.pages[name]
        wants_page = "text/html" in headers.get("accept", "")
        await self.reply(send, status, {
            "content-type": f"text/{'html' if wants_page else 'plain'}; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
            "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; font-src data:; base-uri 'none'; form-action 'none'", **extra,
        }, b"" if scope["method"] == "HEAD" else page if wants_page else plain)

    @staticmethod
    async def reply(send, status, headers, body):
        pairs = [(k.encode(), v.encode()) for k, v in {**headers, "content-length": str(len(body))}.items()]
        await send({"type": "http.response.start", "status": status, "headers": pairs})
        await send({"type": "http.response.body", "body": body})

    async def landing(self, host):
        match = self.pattern.search(host)
        if not match:
            return "gone"
        state = await self.guard(self.redis.get, f"arena:state:{match['id']}")
        if not state or state == "gone":
            return "gone"
        status, _, expires = state.partition("|")
        if status == "stopping" or int(expires) <= time.time():
            return "gone"
        return "failed" if status == "failed" else "starting"  # «ready» here: Traefik has not learnt its address yet

    async def check(self, instance_id, headers):
        if not re.fullmatch(r"[a-z][a-z0-9]{11}", instance_id):
            return "gone"
        if (nonce := headers.get(PROBE_HEADER)) and await self.guard(self.redis.getdel, probe_key(nonce[:64])) == instance_id:
            return "ok"  # our own check that the instance can be reached: neither counted nor stopped
        now = time.gmtime()
        client = self.client(headers)
        base = telemetry.key(instance_id)
        path = headers.get("x-forwarded-uri", "/").partition("?")[0]
        agent = re.sub(r"[^\x20-\x7e]", "", headers.get("user-agent", ""))[:160].strip() or "(sin identificar)"
        minute = time.strftime("%Y-%m-%dT%H:%MZ", now)
        return await self.guard(
            self.count,
            keys=[f"arena:state:{instance_id}", f"arena:rate:{instance_id}:{client}:{minute}", base, f"{base}:minutes", f"{base}:agents", f"{base}:clients", f"{base}:paths"],
            args=[time.strftime("%Y-%m-%dT%H:%M:%SZ", now), minute, agent, client, path[:2048], self.config.gate_max_per_minute, int(time.time()), OTHERS, telemetry.KEEP])

    def client(self, headers):
        """HMAC of the address, 16 hex characters. The last hop is Traefik's peer; each trusted proxy in front moves one to the left."""
        chain = [x.strip() for x in headers.get("x-forwarded-for", "").split(",") if x.strip()]
        text = chain[max(len(chain) - 1 - self.config.trusted_proxy_hops, 0)] if chain else ""
        try:
            address = ipaddress.ip_address(text)
            if address.version == 6:
                address = address.ipv4_mapped or ipaddress.ip_network((address, 64), strict=False).network_address
            text = str(address)
        except ValueError:
            text = "?"
        return hmac.new(self.salt, text.encode(), hashlib.sha256).hexdigest()[:16]

    async def guard(self, call, *args, **kwargs):
        """None when Valkey does not answer. After a failure it is left alone for a moment, so requests do not queue up on it."""
        if time.monotonic() < self.silent_until:
            return None
        try:
            return await call(*args, **kwargs)
        except Exception as e:
            self.silent_until = time.monotonic() + 2
            log.warning("valkey does not answer (%s): letting everything through", type(e).__name__)
            return None


def create_app(config=None, redis=None, ctf_url=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = config or Config.from_env()
    redis = redis or Redis.from_url(config.redis_url, decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5, max_connections=200)
    if ctf_url is None:
        port = f":{config.instance_port}" if config.instance_port else ""
        parent = config.instance_domain.partition(".")[2] or config.instance_domain
        ctf_url = os.environ.get("CTF_URL") or f"{config.instance_scheme}://ctf.{parent}{port}/challenges"
    return Gate(config, redis, ctf_url)
