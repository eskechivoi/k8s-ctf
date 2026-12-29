"""Why an instance does not work, told to somebody who has never seen Kubernetes. `detail` is for the administration."""
import re

from .errors import issue

LISTENING = re.compile(
    r"(?:running on|listening (?:at|on)|server (?:started|running|listening)(?: at| on)?|development server|started server on|ready on|escuchando en|local:)"
    r"\W{0,6}(?:https?://|tcp://)?\(?(?:https?://)?(?P<host>[\w.*\[\]:-]*?):?(?:\s*port\s*)?(?P<port>\d{2,5})(?![.\d])", re.I)


# Colours, cursor movements and window titles that programs write for a terminal.
ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][0-9A-B]|[@-Z\\^_=>78])")


def plain(log):
    return ESCAPES.sub("", log).replace("\r\n", "\n")


def _with(problem, detail):
    return {**problem, "detail": (detail or "")[-4000:] or None}


def last_lines(log, count=8):
    return "\n".join([line for line in (log or "").splitlines() if line.strip()][-count:])[-1500:]


def image_pull(service, image, reason):
    low = (reason or "").lower()
    if "unauthorized" in low or "denied" in low or "forbidden" in low or "not found" in low or "no-existe" in image or "manifest unknown" in low:
        return _with(issue("image_pull", f"No se puede descargar la imagen «{image}» de «{service}»: no existe o es privada.", "Comprueba que el nombre y la versión están bien escritos. Si la imagen es tuya, sube el Dockerfile en su lugar."), reason)
    if "toomanyrequests" in low or "rate limit" in low:
        return _with(issue("image_rate_limit", "Docker Hub ha limitado las descargas por un rato.", "Espera unos minutos. Seguimos intentándolo solos."), reason)
    return _with(issue("image_pull", f"No se puede descargar la imagen de «{service}».", "Seguimos intentándolo. Si no se arregla en un par de minutos, avisa a la organización."), reason)


def crash(service, exit_code, log):
    lines = last_lines(log)
    hint = "Mira el registro del contenedor: lo último que escribió suele decir el motivo."
    low = lines.lower()
    if exit_code == 0:
        return _with(issue("exits", f"«{service}» arranca, termina y se cierra.", "La orden de inicio (CMD) tiene que quedarse en marcha, como un servidor. Revisa que no lance el programa en segundo plano."), lines)
    if re.search(r"nsjail|unshare|is the container not privileged|CLONE_NEW", lines) and re.search(r"not permitted|privileged|permission denied|failed", low):
        hint = "La imagen usa una jaula (pwn.red/jail, nsjail) que necesita permisos totales sobre el servidor. Parte de una imagen normal, como «ubuntu:24.04», y abre tu programa con socat, como en el ejemplo «Servicio de terminal»."
    elif m := re.search(r"No module named '?([\w.]+)", lines):
        hint = f"Falta el módulo de Python «{m[1]}». Añádelo a requirements.txt o instálalo en el Dockerfile."
    elif m := re.search(r"Cannot find module '([^']+)'", lines):
        hint = f"Node no encuentra «{m[1]}». Comprueba que el Dockerfile ejecuta «npm install» y copia ese fichero."
    elif exit_code == 127 or "not found" in low:
        hint = "La orden de inicio llama a un programa que no está en la imagen. Instálalo en el Dockerfile o corrige el nombre."
    elif exit_code == 126 or "permission denied" in low:
        hint = "Falta un permiso. Si es el programa de inicio, añade al Dockerfile «RUN chmod +x» con su ruta."
    elif "exec format error" in low:
        hint = "El programa se compiló para otro tipo de procesador, o al script le falta la primera línea «#!/bin/sh»."
    elif "address already in use" in low:
        hint = "Dos programas intentan usar el mismo puerto dentro del contenedor."
    elif "read-only file system" in low:
        hint = "El reto intenta escribir y su disco es de solo lectura. Desactiva esa opción o indica una carpeta temporal."
    return _with(issue("crash", f"«{service}» se cierra nada más arrancar (código {exit_code}).", hint), lines)


def cannot_start(service, message):
    low = (message or "").lower()
    hint = "Revisa la orden de inicio (CMD o ENTRYPOINT) del Dockerfile."
    if "permission denied" in low:
        hint = "El programa de inicio no tiene permiso para ejecutarse. Añade al Dockerfile «RUN chmod +x» con su ruta."
    elif "no such file" in low or "not found" in low:
        hint = "El programa de inicio no está en la imagen. Comprueba la ruta y que el script tenga saltos de línea de Linux (LF)."
    elif "non-root" in low or "runasnonroot" in low:
        hint = "La imagen necesita ejecutarse como root. Activa esa opción en el reto."
    return _with(issue("cannot_start", f"«{service}» no puede arrancar.", hint), message)


def out_of_memory(service, limit):
    return _with(issue("out_of_memory", f"«{service}» se ha quedado sin memoria ({limit}).", "Sube la memoria del servicio en la configuración del reto."), None)


def port_closed(service, port, log):
    lines, hint = last_lines(log), f"Comprueba que tu programa escucha en el puerto {port} y en la dirección 0.0.0.0, no en 127.0.0.1."
    for m in LISTENING.finditer(log or ""):
        host, seen = m["host"].strip("[]"), int(m["port"])
        if seen != port:
            hint = f"Según su registro, el programa escucha en el {seen}. Cambia el puerto del reto a {seen}."
        elif host.startswith("127.") or host in ("localhost", "::1"):
            return _with(issue("only_localhost", f"«{service}» solo acepta conexiones desde dentro de su contenedor (127.0.0.1).", "Haz que escuche en 0.0.0.0. En Flask: app.run(host=\"0.0.0.0\"). En Node: listen(puerto, \"0.0.0.0\")."), lines)
        else:
            continue
        break
    return _with(issue("port_closed", f"«{service}» está en marcha, pero nadie responde en el puerto {port}.", hint), lines)


def no_room(message):
    return _with(issue("no_room", "Ahora mismo no queda sitio en los servidores para esta instancia.", "Espera un par de minutos: arrancará sola cuando se libere hueco. Si pasa a menudo, hay que añadir un servidor."), message)


def disk_full(service):
    return _with(issue("disk_full", f"«{service}» ha llenado su espacio en disco.", "Reinicia la instancia. Si vuelve a pasar, el reto escribe demasiado."), None)


def rejected(message):
    return _with(issue("rejected", "La plataforma no ha podido crear los contenedores del reto.", "Revisa la CPU y la memoria que pide. Si están bien, avisa a la organización."), message)


def conclusive(log, port):
    """Whether the log alone proves that nobody will ever answer on `port`, so there is no point in waiting more."""
    seen = [(m["host"].strip("[]"), int(m["port"])) for m in LISTENING.finditer(log or "")]
    return bool(seen) and all(p != port or h.startswith("127.") or h in ("localhost", "::1") for h, p in seen)
