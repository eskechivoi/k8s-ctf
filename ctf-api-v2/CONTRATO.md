# Contrato de la API

Lo que puede usar quien quiera encender retos desde fuera: CTFd con un plugin, u otra web. Nada de esto depende de CTFd.

## `spec` de despliegue (JSON, lo produce el análisis y lo guarda `ArenaChallenge.spec`)
```json
{
  "services": [{
    "name": "web", "image": "localhost:31500/arena/retoweb-12/web@sha256:…",
    "command": null, "args": null, "env": {"DB_HOST": "db"},
    "ports": [8000],
    "resources": {"cpu": "250m", "memory": "256Mi"},
    "run_as_root": true, "read_only": false, "capabilities": [],
    "flag": {"env": "FLAG", "file": "/flag.txt"}
  }],
  "expose": [{"service": "web", "port": 8000, "protocol": "http", "label": "Web"}],
  "internet": false
}
```
- `protocol`: `http` (subdominio) o `tcp` (`nc host puerto`). Varios `expose` permitidos; el primer http usa `<id>`, los siguientes `<id>-<service>`.
- Los servicios se ven entre sí por `name`, como en compose. `flag` puede faltar; la flag se inyecta como variable y/o fichero (montaje `subPath`, solo lectura, modo 0444). Nunca se guarda en `spec`.
- El servicio que recibe la flag por defecto: el primero expuesto.
- `run_as_root` true significa «tal como diga la imagen». `capabilities` solo admite lista blanca: `NET_BIND_SERVICE, CHOWN, SETUID, SETGID, DAC_OVERRIDE, FOWNER, SYS_CHROOT, KILL, SETPCAP, SETFCAP, AUDIT_WRITE, MKNOD, NET_RAW, FSETID, SYS_PTRACE`. Las que Docker da por defecto (salvo `NET_RAW` y `MKNOD`) se conceden siempre para que «si va en mi Docker, va aquí».
- `privileged`, `network_mode: host`, montajes del host, `docker.sock`, `pid: host` se rechazan con una explicación.

## API del orquestador (solo red interna)
Cabecera `Authorization: Bearer $ORCHESTRATOR_TOKEN` en todo salvo `/healthz`. Errores: `{"error": {"code": "snake_case", "message": "texto en español para mostrar", "hint": "qué hacer, o null", "detail": "técnico, solo para administración, o null"}}`.

| Método y ruta | Entrada | Salida |
|---|---|---|
| `POST /v1/analyze` | multipart `archive` (.zip, .tar.gz, .tgz) | `Analysis` |
| `POST /v1/builds` | multipart `archive`, campos `key` (slug del reto), `spec` (JSON opcional que corrige el análisis) | 202 `Build` |
| `GET /v1/builds/{id}` | `?log_from=N` | `Build` con las líneas nuevas |
| `DELETE /v1/builds/{id}` | | 204, cancela |
| `POST /v1/instances` | `{"id"?, "challenge": "12", "owner": "u7"\|"t3"\|"trial-u7", "spec": {…}, "flag": "SUGUS{…}"\|null, "ttl_seconds": 3600}` | 202 `Instance`; 409 `already_exists` con la existente en `detail`; 429 `capacity` |
| `GET /v1/instances` | `?owner=&challenge=` | `{"instances": [Instance]}` |
| `GET /v1/instances/{id}` | | `Instance` o 404 |
| `POST /v1/instances/{id}/extend` | `{"ttl_seconds": 1800}` (desde ahora) | `Instance` |
| `DELETE /v1/instances/{id}` | | 204, idempotente |
| `GET /v1/instances/{id}/logs` | `?service=&tail=200` | `{"services": {"web": "…"}}` |
| `GET /v1/instances/{id}/telemetry` | | `Telemetry` |
| `GET /v1/cluster` | | `{"nodes":[{"name","ready","roles","cpu_capacity","cpu_requested","memory_capacity","memory_requested","instances"}],"instances":{"running","starting","limit"},"builder":{"ok"},"registry":{"ok"}}` |
| `GET /healthz` | | `{"ok": true}` |

```
Analysis  {"kind":"dockerfile"|"compose"|"image"|"static", "name":str|null, "spec":Spec|null, "challenge":ChallengeYml|null,
           "files":[str], "flag_files":[{"service","file":str|null,"path":str|null}], "problems":[Issue], "warnings":[Issue]}      Issue {"code","message","hint","path"|null}
Build     {"id","key","status":"queued"|"building"|"succeeded"|"failed"|"cancelled","progress":0-100,"step":str,
           "log":[str],"next_log":int,"spec":Spec|null,"error":Issue|null,"created_at","finished_at"}
Instance  {"id","challenge","owner","status":"starting"|"ready"|"failed"|"stopping","created_at","expires_at",
           "endpoints":[{"label","protocol","url"|null,"host"|null,"port"|null,"command"|null}],
           "problem":Issue|null,"node":str|null}
Telemetry {"requests":int,"first_at","last_at","peak_per_minute":int,"per_minute":{"2026-12-25T10:00Z":int},
           "distinct_paths":int,"agents":{"python-requests/2.32":int},"clients":{"<hash ip>":int}}
```
Fechas en ISO 8601 UTC con `Z`. `id` de instancia: 12 caracteres `[a-z0-9]`, empieza por letra, aleatorio criptográfico (la URL no se puede adivinar). Es lo único que hace falta para entrar en ella, y cualquier contenedor puede leer por DNS los nombres de los namespaces y servicios de los demás: **el id no aparece nunca en el nombre de un objeto de Kubernetes**, solo en etiquetas y en lo que lee Traefik. El namespace es `arena-i-` más un HMAC del id; para encontrarlo se busca la etiqueta `arena.instance`.
Un zip con una única carpeta dentro se trata como si fuera su contenido. `kind: static`: no hay nada que desplegar, solo ficheros para descargar. El estudio ofrece como descargas los que parecen para los jugadores (`studio/downloads.py`).
`flag_files` dice dónde acaba dentro del contenedor cada fichero de flag del zip (`orchestrator/app/flagfile.py` sigue `COPY`, `.dockerignore`, `WORKDIR`, etapas y `RUN mv`). `file: null`: no se puede saber.
`Analysis.challenge` sale de un `challenge.yml` compatible con ctfcli, si lo hay (name, category, description, value, type, flags, tags, hints, files, connection_info, attribution…).

Un reto con el que solo se da una imagen (`image: nginx:1.27`) usa `POST /v1/instances` con esa imagen en `spec`, sin construir.

### Construcciones
Un Dockerfile es un programa de un desconocido, y lo que deja en marcha puede hacerse con el BuildKit que lo construye. Por eso **dos construcciones nunca comparten máquina, y en la máquina no hay nada que robar**:
- Cada construcción tiene su pod con BuildKit sin privilegios en `arena-builds`. Se borra al acabar, fallar, cancelarse o pasarse de tiempo. Si el orquestador muere, otra réplica lo barre, y el propio pod tiene fecha de caducidad.
- Tope de CPU, memoria, disco y procesos (`pod-max-pids` del nodo), y de construcciones a la vez (`sizes.*.builds`).
- Red: sale a Internet, al DNS y a `mirror`; a ninguna dirección interna ni nodo. Solo entra el orquestador, con un certificado que vale para esa construcción.
- No recibe contraseñas. El orquestador recoge la imagen, comprueba que está entera y la sube él al registro. Lo que diga el pod no se cree: podría ser del autor.
- La caché es de cada servicio de cada reto (`arena/<reto>/<servicio>:cache`); la lleva y la trae el orquestador, y solo viajan las capas que cambian.
- `mirror` es una copia de Docker Hub de la que se lee y en la que no se puede escribir. Si falla, BuildKit va a Docker Hub por su cuenta.

Medido en local (16 procesadores, 2 por construcción), en segundos:

| | Con un BuildKit para todos: primera / repetir con un cambio | Ahora: primera / repetir con un cambio |
|---|---|---|
| Python pequeño (alpine) | 3,6 / 1,1 | 4-9 / 4-7 |
| Flask con pip (slim) | 4,5 / 1,3 | 7-14 / 5 |
| Debian con gcc y apt | 23,9 / 1,4 | 21-24 / 7-8 |

### Variables del orquestador
`ORCHESTRATOR_TOKEN`, `BACKEND` (`kubernetes`|`memory`), `REDIS_URL`, `INSTANCE_DOMAIN` (`retos.localhost`), `INSTANCE_SCHEME`, `INSTANCE_PORT` (vacío u `8080`), `TCP_HOST`, `TCP_PORT_RANGE` (`30000-30100`), `BUILD_NAMESPACE`, `BUILD_IMAGE`, `BUILD_RESOURCES` (JSON), `BUILD_DISK`, `BUILD_CONCURRENCY`, `DOCKER_MIRROR`, `REGISTRY_PUSH`, `REGISTRY_PULL`, `REGISTRY_USERNAME`, `REGISTRY_PASSWORD`, `INGRESS_CLASS`, `INGRESS_TLS_SECRET`, `GATE_ADDRESS`, `MAX_INSTANCES`, `CHALLENGE_NODE_SELECTOR` (JSON), `RUNTIME_CLASS`, `SYSTEM_NAMESPACE`, `IP_HASH_SALT`.
`BACKEND=memory` simula todo (construcciones con log, instancias que pasan a `ready` en 2 s, telemetría) sin Kubernetes: es la base de `dev/` y de los tests del plugin.

### gate
`GET /check` lo llama Traefik en cada petición a una instancia: 200 y sigue, 429 con página si una IP supera el límite de esa instancia, 404 con página si caducó. Cuenta en Valkey (sin guardar la IP en claro ni cuerpos ni consultas). Es también el destino del comodín `*.retos.<dominio>`: enseña una página de marca «esta instancia ya no existe / está arrancando». Si Valkey cae, deja pasar.

## Etiquetas de las máquinas
| Etiqueta | Efecto |
|---|---|
| `arena/retos=true` | Si alguna máquina la tiene, las instancias van solo a esas |
| `arena/construcciones=true` | Si alguna la tiene, las construcciones van solo a esas |
| `spec.unschedulable` | No recibe nada nuevo; lo que tiene sigue |

El orquestador lo mira al crear cada instancia o construcción. `CHALLENGE_NODE_SELECTOR`, si está puesto, manda sobre `arena/retos`.

## Rutas nuevas del orquestador
| Ruta | Entrada | Salida |
|---|---|---|
| `GET /v1/cluster` | | Cada nodo añade `"role": "control"\|"challenges"\|"builds"\|"any"`, `"control": bool`, `"accepting": bool`, `"address": str`, `"version": str`, `"os": str`, `"kernel": str`, `"pressure": ["disk"\|"memory"\|"pids"]`, `"builds": int`. Y arriba, `"isolation": {"user_namespaces": bool, "runtime_class": str\|null, "vpn_only": bool}` |
| `PATCH /v1/nodes/{name}` | `{"role"?: "challenges"\|"builds"\|"any", "accepting"?: bool}` | El nodo. 404 `not_found`; 409 `last_node` si no quedaría ninguna donde poner retos. La de control no admite `challenges` si hay otras máquinas (409 `control_node`) |
| `GET /v1/connectivity` | | `{"checked_at": iso\|null, "nodes": [str], "links": [{"from","to","ok": bool,"ms": float\|null,"problem": str\|null}], "services": [{"from","service": "registry"\|"dns"\|"internet","ok","problem"}]}` |

La conectividad la mide `probe`, un DaemonSet con la imagen del orquestador (tercer proceso, `probe`), cada 30 s, sin permisos de Kubernetes. `role` es `control` cuando es el nodo de control y no tiene otra etiqueta.

`ORCHESTRATOR_TOKEN_PREVIOUS`: token anterior que se sigue aceptando mientras se cambia. No deriva nada de él.

## `spec`: varias redes
Cada servicio puede llevar `"networks": ["dmz", "interna"]`. Sin el campo, está en la red común y se ve con todos los que tampoco lo llevan. Con él, solo se ven los que comparten alguna red. Sale de `networks` del compose y se cumple con NetworkPolicy. Sirve para retos de saltar de una máquina a otra.

## Barreras de una instancia
Un jugador puede tener control total del contenedor, así que cada barrera supone rota la anterior:
1. Contenedor: sin privilegios, seccomp, capacidades de lista, `hostUsers: false` si el nodo lo admite, gVisor si se activa.
2. Admisión: nadie, **tampoco el orquestador**, puede crear en `arena-i-*` un pod privilegiado, con rutas del nodo, red del nodo, token de Kubernetes o secretos que no sean los suyos.
3. NetworkPolicy: ni otras instancias, ni la plataforma, ni redes privadas.
4. Cortafuegos de la máquina (nftables, puesto por `arena-infra`): aunque se escape al nodo, no llega a la red de la asociación ni al resto de máquinas salvo a los puertos de la lista.
5. Router: las mismas reglas otra vez, fuera del alcance de la máquina.

## UDP
`expose[].protocol` admite también `udp`, con un puerto del mismo rango que `tcp`. El `command` es `nc -u <host> <puerto>`.
