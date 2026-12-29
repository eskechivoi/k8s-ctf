import json
import os
from dataclasses import dataclass, field


def _bool(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    token: str = ""
    token_previous: str = ""  # still accepted while the web learns the new one; nothing is derived from it
    backend: str = "kubernetes"
    redis_url: str = "redis://127.0.0.1:6379/0"
    instance_domain: str = "retos.localhost"
    instance_scheme: str = "http"
    instance_port: str = ""
    tcp_host: str = "localhost"
    tcp_ports: tuple = (30000, 30100)
    build_namespace: str = "arena-builds"
    build_image: str = "moby/buildkit:v0.35.2-rootless"
    build_resources: dict = field(default_factory=lambda: {"requests": {"cpu": "200m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "3Gi"}})  # of each build
    build_disk: str = "10Gi"
    docker_mirror: str = ""  # host:port of a read-only copy of Docker Hub, over HTTP
    registry_push: str = "registry:5000"
    registry_pull: str = "localhost:31500"
    registry_username: str = ""
    registry_password: str = ""
    registry_insecure: bool = True  # plain HTTP, for the registry inside the cluster
    ingress_class: str = "traefik"
    ingress_tls_secret: str = ""
    ingress_namespace: str = "kube-system"
    ingress_pod_labels: dict = field(default_factory=lambda: {"app.kubernetes.io/name": "traefik"})
    ingress_address: str = ""  # where to find Traefik from inside, if it is not the Service «traefik» of its namespace
    gate_address: str = "http://gate.arena.svc.cluster.local:8000/check"
    max_instances: int = 100
    node_selector: dict = field(default_factory=dict)
    runtime_class: str = ""
    user_namespaces: str = "auto"  # auto, on, off
    allowed_networks: tuple = ()  # who may enter the challenges; empty: anybody
    system_namespace: str = "arena"
    ip_hash_salt: str = ""
    max_archive_mb: int = 200
    max_unpacked_mb: int = 1024
    max_image_mb: int = 3072  # what a build may send back: the image and its cache, compressed
    build_concurrency: int = 2
    build_timeout: int = 1200
    startup_timeout: int = 120
    gate_max_per_minute: int = 1800
    trusted_proxy_hops: int = 0

    @classmethod
    def from_env(cls, env=os.environ):
        def text(name, default):
            return env.get(name) or default

        low, high = text("TCP_PORT_RANGE", "30000-30100").split("-")
        return cls(
            token=env.get("ORCHESTRATOR_TOKEN", ""),
            token_previous=env.get("ORCHESTRATOR_TOKEN_PREVIOUS", ""),
            backend=text("BACKEND", cls.backend),
            redis_url=text("REDIS_URL", cls.redis_url),
            instance_domain=text("INSTANCE_DOMAIN", cls.instance_domain).strip("."),
            instance_scheme=text("INSTANCE_SCHEME", cls.instance_scheme),
            instance_port=env.get("INSTANCE_PORT", ""),
            tcp_host=text("TCP_HOST", cls.tcp_host),
            tcp_ports=(int(low), int(high)),
            build_namespace=text("BUILD_NAMESPACE", cls.build_namespace),
            build_image=text("BUILD_IMAGE", cls.build_image),
            build_resources=json.loads(text("BUILD_RESOURCES", json.dumps(cls().build_resources))),
            build_disk=text("BUILD_DISK", cls.build_disk),
            docker_mirror=env.get("DOCKER_MIRROR", ""),
            registry_push=text("REGISTRY_PUSH", cls.registry_push).strip("/"),
            registry_pull=text("REGISTRY_PULL", cls.registry_pull).strip("/"),
            registry_username=env.get("REGISTRY_USERNAME", ""),
            registry_password=env.get("REGISTRY_PASSWORD", ""),
            registry_insecure=_bool(text("REGISTRY_INSECURE", "true")),
            ingress_class=text("INGRESS_CLASS", cls.ingress_class),
            ingress_tls_secret=env.get("INGRESS_TLS_SECRET", ""),
            ingress_namespace=text("INGRESS_NAMESPACE", cls.ingress_namespace),
            ingress_pod_labels=json.loads(text("INGRESS_POD_LABELS", '{"app.kubernetes.io/name": "traefik"}')),
            ingress_address=env.get("INGRESS_ADDRESS", ""),
            gate_address=text("GATE_ADDRESS", cls.gate_address),
            max_instances=int(text("MAX_INSTANCES", "100")),
            node_selector=json.loads(text("CHALLENGE_NODE_SELECTOR", "{}")),
            runtime_class=env.get("RUNTIME_CLASS", ""),
            user_namespaces=text("USER_NAMESPACES", cls.user_namespaces),
            allowed_networks=tuple(json.loads(text("ALLOWED_NETWORKS", "[]"))),
            system_namespace=text("SYSTEM_NAMESPACE", cls.system_namespace),
            ip_hash_salt=env.get("IP_HASH_SALT", ""),
            max_archive_mb=int(text("MAX_ARCHIVE_MB", "200")),
            max_unpacked_mb=int(text("MAX_UNPACKED_MB", "1024")),
            max_image_mb=int(text("MAX_IMAGE_MB", "3072")),
            build_concurrency=int(text("BUILD_CONCURRENCY", "2")),
            build_timeout=int(text("BUILD_TIMEOUT", "1200")),
            startup_timeout=int(text("STARTUP_TIMEOUT", "120")),
            gate_max_per_minute=int(text("GATE_MAX_PER_MINUTE", "1800")),
            trusted_proxy_hops=int(text("TRUSTED_PROXY_HOPS", "0")),
        )
