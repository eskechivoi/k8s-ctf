import fakeredis
import httpx
import pytest

from app.analyze import analyze
from app.api import create_app
from app.archive import extract
from app.config import Config

from .helpers import make_zip

TOKEN = "a-token-for-the-tests"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config():
    return Config(token=TOKEN, backend="memory", instance_domain="retos.localhost", instance_port="8080", max_instances=5,
                  registry_push="registry:5000", registry_pull="localhost:31500", ip_hash_salt="salt")


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


@pytest.fixture
async def api(config, redis):
    app = create_app(config, redis=redis)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://api", headers={"Authorization": f"Bearer {TOKEN}"}) as client:
            yield client


@pytest.fixture
def unpack(tmp_path):
    def run(data, max_bytes=64 << 20):
        source = tmp_path / "archive"
        source.write_bytes(data)
        return extract(str(source), str(tmp_path / "out"), max_bytes)
    return run


@pytest.fixture
def study(unpack):
    """Files -> analysis, as an author would upload them."""
    def run(files, **options):
        root, _ = unpack(files if isinstance(files, bytes) else make_zip(files, **options))
        return analyze(root, ("registry:5000", "localhost:31500")).result()
    return run
