"""Educated guesses about a container: which port it listens on, and whether it speaks HTTP or raw TCP."""
import os
import re

from .archive import files, read_text

# Image name -> (port, memory it needs to start). Docker Hub declares these ports; the archive cannot show it.
KNOWN = {
    "nginx": (80, None), "httpd": (80, None), "caddy": (80, None), "nginx-unprivileged": (8080, None),
    "wordpress": (80, "512Mi"), "drupal": (80, "512Mi"), "joomla": (80, "512Mi"), "nextcloud": (80, "512Mi"),
    "phpmyadmin": (80, None), "adminer": (8080, None), "tomcat": (8080, "512Mi"), "jetty": (8080, "512Mi"),
    "ghost": (2368, "512Mi"), "jenkins": (8080, "1Gi"), "grafana": (3000, None), "gitea": (3000, None),
    "mysql": (3306, "768Mi"), "mariadb": (3306, "512Mi"), "postgres": (5432, None), "redis": (6379, None),
    "valkey": (6379, None), "mongo": (27017, "512Mi"), "memcached": (11211, None), "rabbitmq": (5672, "512Mi"),
    "elasticsearch": (9200, "2Gi"), "mssql": (1433, "2Gi"), "openssh-server": (2222, None),
}
INTERNAL_PORTS = {3306, 33060, 5432, 6379, 27017, 11211, 1433, 9200, 9300, 5672, 9000}
TCP_PORTS = {21, 22, 23, 25, 110, 143, 1337, 31337, 1024, 4444, 9999, 5555, 7777} | INTERNAL_PORTS - {9200, 9000}
HEAVY = re.compile(r"chrom(e|ium)|puppeteer|playwright|selenium|firefox|openjdk|temurin|corretto|maven|gradle|\bjava\b", re.I)

TCP_TOOLS = re.compile(r"\b(socat|x?inetd|ynetd|ncat|netcat|sshd|dropbear|vsftpd|tcpserver)\b|\bnc(\.\w+)?\s+-|pwn\.red/jail|/redpwn/jail|socketserver|SOCK_STREAM|ThreadingTCPServer|net\.createServer|net\.Listen\(", re.I)
WEB_TOOLS = re.compile(
    r"\b(gunicorn|uvicorn|hypercorn|uwsgi|flask|django|fastapi|starlette|tornado|aiohttp|bottle|streamlit|express|fastify|koa|next|nuxt|vite"
    r"|http-server|http\.server|php|apache2?(ctl)?|httpd|nginx|lighttpd|caddy|tomcat|spring-boot|rails|puma|sinatra|http\.ListenAndServe|createServer|werkzeug|npm|yarn)\b", re.I)
PORT_PATTERNS = [re.compile(p, re.I) for p in (
    r"TCP[46]?-LISTEN:(\d{2,5})", r"OPENSSL-LISTEN:(\d{2,5})",
    r"(?:-b|--bind|--http)[= ]\s*[\"']?(?:[\w.*\[\]:]*:)(\d{2,5})", r"--(?:server\.)?port[= ]\s*[\"']?(\d{2,5})",
    r"php\s+-S\s+[\w.\[\]:]+:(\d{2,5})", r"http\.server\s+(\d{2,5})", r"ynetd\s+(?:-\w+\s+\S+\s+)*-p\s*(\d{2,5})",
    r"\bnc(?:at)?\s+(?:-\S+\s+)*?-\w*[lp]\w*\s+(?:-\S+\s+)*(\d{2,5})", r"runserver\s+[\w.:]*?(\d{2,5})\b",
    r"^\s*port\s*=\s*(\d{2,5})\s*$", r"^\s*listen\s+(?:[\w.\[\]:]*:)?(\d{2,5})\b", r"\.listen\(\s*(\d{2,5})",
    r"app\.run\([^)]*port\s*=\s*(\d{2,5})", r"uvicorn\.run\([^)]*port\s*=\s*(\d{2,5})", r"ListenAndServe\(\s*\"[^\"]*:(\d{2,5})\"",
    r"net\.Listen\(\s*\"tcp\"\s*,\s*\"[^\"]*:(\d{2,5})\"", r"\(\s*[\"'](?:0\.0\.0\.0|::)?[\"']\s*,\s*(\d{2,5})\s*\)", r"^\s*PORT\s*=\s*(\d{2,5})\b",
    r"\b(?-i:PORT)[\"'\]]*\s*(?:\|\||\?\?|,)\s*[\"']?(\d{2,5})\b",
)]
LOOPBACK = re.compile(r"(?:127\.0\.0\.1|localhost)[\"']?\s*[:,]\s*\d{2,5}\s*\)|--(?:host|bind)[= ]\s*(?:127\.0\.0\.1|localhost)|-b\s+(?:127\.0\.0\.1|localhost)", re.I)
CODE = (".py", ".js", ".mjs", ".ts", ".go", ".rb", ".php", ".sh", ".conf", ".cfg", ".ini", ".xinetd", ".toml", ".yml", ".yaml")


def image_key(image):
    path, _, tag = image.split("@")[0].rpartition(":") if ":" in image.split("@")[0].rsplit("/", 1)[-1] else (image.split("@")[0], "", "")
    return path.rsplit("/", 1)[-1].lower(), tag.lower()


def known_port(image):
    name, tag = image_key(image or "")
    if name == "php":
        return 80 if "apache" in tag else 9000 if "fpm" in tag else None
    return KNOWN.get(name, (None, None))[0]


def default_memory(image, texts=""):
    name, _ = image_key(image or "")
    if name in KNOWN and KNOWN[name][1]:
        return KNOWN[name][1]
    return "768Mi" if HEAVY.search(f"{image}\n{texts}") else "256Mi"


def evidence(stage, context):
    """(start command and the files it names, source code of the context)"""
    start = "\n".join([stage.start, *stage.all_runs()]) if stage else ""
    named, code, budget = [start], [], 80
    if context:
        for name in files(context):
            base = os.path.basename(name)
            if "node_modules" in name or budget <= 0:
                continue
            is_named = stage and base in stage.start
            if is_named or base.endswith(CODE) or "xinetd" in name or base in ("Procfile", "supervisord.conf"):
                budget -= 1
                path = os.path.join(context, name)
                if os.path.islink(path) or not os.path.isfile(path):
                    continue
                (named if is_named else code).append(read_text(path, 64 * 1024))
    return "\n".join(named), "\n".join(code)


def ports(stage, start, code):
    """Ports in order of confidence."""
    fixed = str(stage.env.get("PORT", "")) if stage else ""
    if fixed.isdigit() and 0 < int(fixed) < 65536 and re.search(r"\bPORT\b", start + code):
        return [int(fixed)]
    for text in (start, code):
        found = [int(m[1]) for p in PORT_PATTERNS for m in p.finditer(text) if 1 <= int(m[1]) <= 65535]
        if found:
            return list(dict.fromkeys(found))
    if "flask" in start.lower() or "app.run(" in start + code:
        return [5000]
    if "uvicorn" in start.lower() or "gunicorn" in start.lower() or "runserver" in start:
        return [8000]
    return []


def protocol(port, image, start, code):
    if port in (80, 443, 8080, 8443) or (known_port(image) == port and port not in TCP_PORTS):
        return "http"
    if port in (21, 22, 23) or re.search(r"\b(socat|x?inetd|ynetd|ncat|sshd)\b|\bnc\s+-", start):
        return "tcp"
    if WEB_TOOLS.search(start):
        return "http"
    if TCP_TOOLS.search(start) or TCP_TOOLS.search(image or ""):
        return "tcp"
    web, tcp = len(WEB_TOOLS.findall(code)), len(TCP_TOOLS.findall(code))
    if web or tcp:
        return "http" if web >= tcp else "tcp"
    return "tcp" if port in TCP_PORTS else "http"


def loopback_only(stage, start, code):
    """The most common beginner mistake: it works on their machine and nobody else can reach it."""
    if LOOPBACK.search(start):
        return True
    runs_file = stage and re.search(r"\bpython[\d.]*\s+(-\w\s+)*\S+\.py", stage.start)
    if runs_file:
        calls = re.findall(r"\bapp\.run\(([^)]*)\)", start)
        return bool(calls) and all("host" not in c for c in calls)
    return "flask run" in start.lower().replace("-m ", "") and "--host" not in start and "FLASK_RUN_HOST" not in (stage.env if stage else {})
