"""BuildKit errors in plain Spanish, with the line of the log that shows the cause."""
import re

from .errors import issue

# (code, pattern over the error and the last lines, message, hint). First match wins; {1} is the first group.
RULES = [
    ("copy_missing", r'failed to calculate checksum.*?"/?([^"]+)": not found|"/?([^"]+)": not found$', "El Dockerfile copia «{1}», pero no está en el ZIP.", "Añádelo al ZIP o corrige su nombre. En Linux importan las mayúsculas."),
    ("registry_forbidden", r"denied by policy|source .*not allowed by policy", "El Dockerfile usa una imagen del almacén interno de la plataforma.", "Parte de una imagen pública, como «python:3.12-slim»."),
    ("base_image_missing", r"(\S+): failed to resolve source metadata.*(?:not found|denied|unauthorized|authorization failed|does not exist)", "La imagen base «{1}» no existe o es privada.", "Revisa la línea FROM: nombre y versión, por ejemplo «python:3.12-slim»."),
    ("base_image_rate_limit", r"toomanyrequests|rate limit", "Docker Hub ha limitado las descargas por un rato.", "Espera unos minutos y vuelve a construir."),
    ("dockerfile_syntax", r"dockerfile parse error on line (\d+): (?:unknown instruction: (\S+))?", "El Dockerfile tiene un error en la línea {1}.", "Revisa esa línea: cada una debe empezar por una instrucción como FROM, RUN, COPY o CMD."),
    ("dockerfile_empty", r"file with no instructions|no build stage in current context", "El Dockerfile no empieza por FROM.", "La primera línea tiene que decir de qué imagen partes."),
    ("target_missing", r"target stage \"?([\w.-]+)\"? could not be found", "El Dockerfile no tiene la etapa «{1}».", "Revisa «target» en el docker-compose.yml."),
    ("apt_package", r"E: Unable to locate package (\S+)", "No existe el paquete «{1}».", "Pon «apt-get update &&» justo antes de «apt-get install», en el mismo RUN, y revisa el nombre."),
    ("apt_package", r"E: Package '([^']+)' has no installation candidate", "El paquete «{1}» no está en esa versión de Debian o Ubuntu.", "Busca su nombre actual o cambia la imagen base."),
    ("apt_sources", r"does not have a Release file|404\s+Not Found \[IP", "La versión de Debian o Ubuntu de la imagen base ya no tiene paquetes.", "Usa una imagen base más reciente."),
    ("apk_package", r"ERROR: unable to select packages:|(\S+) \(no such package\)", "Alpine no encuentra uno de los paquetes.", "Revisa los nombres en «apk add»: en Alpine a veces cambian."),
    ("pip_package", r"No matching distribution found for (\S+)", "Python no encuentra el paquete «{1}».", "Revisa el nombre y la versión en requirements.txt, y que sirva para la versión de Python de la imagen."),
    ("pip_file", r"Could not open requirements file.*?'([^']+)'", "Falta el fichero «{1}» al instalar los paquetes de Python.", "Cópialo con COPY antes de ejecutar pip."),
    ("pip_managed", r"externally-managed-environment", "La imagen base no deja instalar paquetes con pip directamente.", "Parte de «python:3.12-slim», o añade «--break-system-packages» a la orden pip."),
    ("npm_package", r"npm (?:ERR!|error) 404\s+(?:Not Found - GET \S+/|')?([^\s'/]+)", "npm no encuentra el paquete «{1}».", "Revisa el nombre y la versión en package.json."),
    ("npm_lock", r"npm (?:ERR!|error).*(?:npm ci.*package-lock|package-lock.*npm ci|can only install with an existing package-lock)", "«npm ci» necesita un package-lock.json que coincida con package.json.", "Incluye ese fichero en el ZIP, o usa «npm install»."),
    ("compiler_missing", r"(gcc|cc|g\+\+|make|cmake|cargo)['\"]?: (?:not found|No such file or directory|command not found)|unable to execute '(gcc|cc)'", "Falta un compilador ({1}) en la imagen.", "Instálalo antes, por ejemplo «apt-get install -y build-essential»."),
    ("command_missing", r"(?:sh|bash): (?:line )?\d+: ([\w./+-]+): (?:command )?not found|/bin/sh: ([\w./+-]+): not found|exec: \"([^\"]+)\": executable file not found", "La orden «{1}» no existe en la imagen.", "Instálala en el Dockerfile antes de usarla."),
    ("disk_full", r"no space left on device", "El servidor de construcción se ha quedado sin espacio.", "No es culpa de tu reto. Avisa a la organización."),
    ("network", r"Temporary failure (?:in name resolution|resolving)|Could not resolve host:? ?(\S+)?|network is unreachable|i/o timeout|TLS handshake timeout", "La construcción no ha podido descargar algo de Internet.", "Vuelve a intentarlo. Si se repite, avisa a la organización."),
    ("entitlement", r"entitlement|insecure is not allowed|network\.host is not allowed", "El Dockerfile pide permisos especiales que no damos.", "Quita «--security=insecure» o «--network=host» de las líneas RUN."),
    ("exec_format", r"exec format error", "La imagen base es para otro tipo de procesador.", "Quita «--platform» de la línea FROM o usa una imagen para amd64."),
    ("permission", r"[Pp]ermission denied", "Una orden del Dockerfile no tiene permiso para hacer lo que intenta.", "Si es un script, añade antes «RUN chmod +x». Si es por el usuario, pon «USER» después de instalar."),
    ("builder_down", r"connection refused|failed to list workers|connection error|closing transport|error reading from server|no such host", "El servicio de construcción no responde.", "No es culpa de tu reto. Espera un minuto y vuelve a intentarlo."),
]
RULES = [(code, re.compile(pattern, re.M | re.S if code == "npm_lock" else re.M), message, hint) for code, pattern, message, hint in RULES]


def build_problem(error, lines):
    """`error` is what buildctl printed; `lines` is the end of the log."""
    text = "\n".join([*lines[-60:], error])
    for code, pattern, message, hint in RULES:
        if m := pattern.search(text):
            word = next((g for g in m.groups() if g), "") if m.groups() else ""
            start = text.rfind("\n", 0, m.start()) + 1
            end = text.find("\n", m.end())
            culprit = text[start:end if end > 0 else None].strip()[:400]
            return {**issue(code, message.replace("{1}", word[:120]), hint), "detail": culprit}
    if m := re.search(r'process "(?:/bin/sh -c )?(.+?)" did not complete successfully: exit code: (\d+)', error, re.S):
        culprit = next((line for line in reversed(lines) if re.search(r"error|fail|cannot|not found", line, re.I)), lines[-1] if lines else "")
        command = " ".join(m[1].split())
        said = f" Lo último que dijo: {culprit.strip()[:300]}" if culprit else ""
        return {**issue("command_failed", f"Ha fallado esta orden del Dockerfile: «{command[:160]}».{said}", "Mira el registro, justo encima del error, y pruébala en tu ordenador con «docker build»."), "detail": error[-1000:]}
    return {**issue("build_failed", "Docker no ha podido construir el reto.", "Mira las últimas líneas del registro y prueba en tu ordenador con «docker build»."), "detail": error[-1000:]}
