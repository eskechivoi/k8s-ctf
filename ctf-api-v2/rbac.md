# Lo que el orquestador necesita del clúster

Para quien mantiene `chart`. Los procesos `gate` y `probe` no usan la API de Kubernetes: no les montes el token (`automountServiceAccountToken: false`).

## Permisos

Están en `chart/templates/rbac.yaml` y `builds.yaml`, y el orquestador no necesita ninguno más:

| Dónde | Qué puede |
|---|---|
| Todo el clúster | Crear, cambiar y borrar namespaces; ver pods, sus registros, nodos y deployments; marcar nodos; crear servicios, secretos, cuotas, deployments, ingress, middlewares y reglas de red; borrar ingress |
| `arena-builds` | Ver, crear y borrar pods |

Las instancias viven en namespaces que se crean y se borran sobre la marcha, así que los permisos tienen que ser de todo el clúster. Varias `ValidatingAdmissionPolicy` los recortan, y sin ellas no hay que instalarlo:

- `arena-orchestrator` (`rbac.yaml`) rechaza cualquier escritura fuera de `arena-i-*`, salvo pods, secretos y reglas de red en `arena-builds`. Además:
  - Los namespaces solo llevan sus propias etiquetas.
  - Los Ingress solo publican nombres de un nivel bajo el dominio de los retos, sin certificado propio.
  - Los Service no son `LoadBalancer` ni tienen `externalIPs`, y sus puertos de nodo están dentro de `challenges.tcpPorts`.
  - De un nodo solo cambia `arena/retos`, `arena/construcciones` y `spec.unschedulable`.
- `arena-instance-pods` y `arena-instance-deployments` (`instances.yaml`) dicen cómo es un pod en `arena-i-*`, **lo cree quien lo cree**: sin privilegios, sin nada del nodo, con seccomp, con límites, con capacidades de la lista de `app/spec.py`, y sin más volúmenes que carpetas temporales, la flag y los nombres. `arena-instance-extras` impide añadir contenedores a uno que ya está en marcha, también con `kubectl debug`.
- `arena-builds` solo admite ahí la imagen de BuildKit, sin privilegios, sin volúmenes del nodo, sin token de Kubernetes, con límites y con fecha de caducidad.

El orquestador no puede leer secretos ni ejecutar órdenes dentro de los contenedores.

**Si `app/manifests.py` empieza a usar algo nuevo en un pod, hay que admitirlo antes en `instances.yaml`**, o no arrancará ningún reto. `tests/cluster/check_cluster.py` prueba uno a uno los objetos prohibidos.

## Procesos

| | API | gate | probe |
|---|---|---|---|
| Orden | `api` (por defecto) | `args: ["gate"]` | `args: ["probe"]` |
| Puerto y salud | 8000, `/healthz` | 8000, `/healthz` | 8000, `/healthz` |
| Réplicas | Las que quieras | Las que quieras | Una en cada máquina (DaemonSet) |
| Disco | Solo escribe en `/tmp`: `emptyDir` con sitio para `(MAX_ARCHIVE_MB + MAX_UNPACKED_MB + MAX_IMAGE_MB) x` construcciones a la vez | Ninguno | Ninguno |
| Necesita | Kubernetes, Valkey, registro | Solo Valkey | Llegar a las demás `probe`, al registro y a Internet |

La imagen usa el usuario 10001 y admite `readOnlyRootFilesystem: true` y `capabilities: {drop: [ALL]}`.
`probe` no lleva ninguna clave, porque una máquina de retos puede acabar en manos de un jugador. Mira cada 30 segundos y guarda lo que ve; la API se lo pregunta. Sus variables son `PROBE_PEERS` (un Service sin IP con todas, también las que no contestan) y `PROBE_REGISTRY` (`host:puerto`).
Dale a la API `terminationGracePeriodSeconds: 30`: al cerrarse marca como fallidas las construcciones que llevaba.

## Variables además de las del contrato

Todas son opcionales.

| Variable | Por defecto | Para qué |
|---|---|---|
| `INGRESS_NAMESPACE`, `INGRESS_POD_LABELS` | `kube-system`, `{"app.kubernetes.io/name": "traefik"}` | De dónde puede venir el tráfico web de los retos. Si Traefik está en otro sitio, cámbialo o los retos no abrirán |
| `INGRESS_ADDRESS` | `http(s)://traefik.<INGRESS_NAMESPACE>.svc.cluster.local` | Por dónde comprueba la API que se puede entrar a un reto web antes de darlo por listo |
| `REGISTRY_INSECURE` | `true` | El registro habla HTTP sin cifrar. Pon `false` si es externo y usa HTTPS |
| `BUILD_NAMESPACE`, `BUILD_IMAGE` | `arena-builds`, `moby/buildkit:…-rootless` | Dónde y con qué se construye. Tienen que coincidir con la política `arena-builds` |
| `BUILD_RESOURCES`, `BUILD_DISK` | 2 CPU y 3 GiB, `10Gi` | Lo que puede gastar cada construcción |
| `DOCKER_MIRROR` | vacío | `host:puerto` de una copia de Docker Hub, por HTTP, de la que leen las construcciones |
| `MAX_IMAGE_MB` | `3072` | Lo que puede pesar la imagen que devuelve una construcción, con su caché |
| `USER_NAMESPACES` | `auto` | `hostUsers: false` en los retos: ser root dentro no es ser root en el nodo. `auto`: si lo admiten todas las máquinas que pueden recibir retos |
| `ALLOWED_NETWORKS` | `[]` | Lista JSON de redes desde las que se entra a los retos. Vacía: desde cualquier sitio |
| `ORCHESTRATOR_TOKEN_PREVIOUS` | vacío | Token anterior, que se sigue aceptando mientras se cambia |
| `MAX_ARCHIVE_MB`, `MAX_UNPACKED_MB` | `200`, `1024` | Límites de lo que se sube |
| `BUILD_CONCURRENCY`, `BUILD_TIMEOUT` | `2`, `1200` | Construcciones a la vez (entre todas las réplicas) y segundos como máximo |
| `STARTUP_TIMEOUT` | `120` | Segundos antes de decir que nadie escucha en el puerto |
| `GATE_MAX_PER_MINUTE` | `1800` | Peticiones por minuto de una IP a una instancia |
| `TRUSTED_PROXY_HOPS` | `0` | Proxies de confianza delante de Traefik (1 con Cloudflare) |
| `CTF_URL` | `ctf.<dominio>/challenges` | Enlace «Volver a los retos» de las páginas del gate |

`IP_HASH_SALT` debe ser igual en todas las réplicas del gate. La huella es `HMAC-SHA256(sal, ip)`, los primeros 16 caracteres; de IPv6 se usa la red /64.

## Usuarios propios

Cada kubelet dice en su nodo (`status.runtimeHandlers`) si su containerd los admite, pero no mira el kernel, así que el orquestador exige además Linux 6.3. Lo que no se puede saber de antemano, como un disco que no los admite o una imagen con usuarios raros, se descubre probando: un servicio que no arranca con ellos se enciende otra vez sin ellos, y la imagen se recuerda una semana. Solo ocurre antes de que la instancia esté lista. Después no, porque un jugador podría tirar el reto a propósito para quitarse la barrera.

Con gVisor (`RUNTIME_CLASS`) no se usan en `auto`, y nunca en un servicio que pida `MKNOD`.

## Cambiar el token

Del token sale el nombre del namespace de cada instancia nueva. Las que ya están en marcha se encuentran por su etiqueta, así que cambiarlo no las corta.

```bash
viejo=$(kubectl -n arena get secret arena-secrets -o 'jsonpath={.data.ORCHESTRATOR_TOKEN}')
nuevo=$(printf %s "$(openssl rand -hex 24)" | base64 -w 0)
# 1. Valen los dos
kubectl -n arena patch secret arena-secrets -p "{\"data\": {\"ORCHESTRATOR_TOKEN\": \"$nuevo\", \"ORCHESTRATOR_TOKEN_PREVIOUS\": \"$viejo\"}}"
kubectl -n arena rollout restart deploy/orchestrator
# 2. La web, con el nuevo. Si está en otra máquina, pónselo allí; si no: kubectl -n arena rollout restart deploy/ctfd
# 3. Deja de valer el viejo
kubectl -n arena patch secret arena-secrets -p '{"data": {"ORCHESTRATOR_TOKEN_PREVIOUS": null}}'
kubectl -n arena rollout restart deploy/orchestrator
```

## La web en otra máquina

Con `web.enabled: false` la API sale por una entrada propia de Traefik, `api`, en el puerto 8443. Solo contesta a `api.<dominio>` y solo a `api.allowedNetworks`; el token hace falta igual. Los Ingress de los retos nombran su entrada (`web` o `websecure`), así que ninguno contesta en esa.

La web necesita el mismo `ORCHESTRATOR_TOKEN` que hay en `arena-secrets`.

## Quién puede entrar en un reto

Con `ALLOWED_NETWORKS`, los retos web y la página comodín solo contestan a esas redes, porque Traefik ve la dirección de cada visitante. En los de terminal (`nc`) no siempre se puede: el puerto se abre en todas las máquinas, y la que recibe al jugador tapa su dirección al pasar la conexión a otra. El orquestador lo cierra en la instancia si hay una sola máquina de retos y es la misma que la de entrada (`TCP_HOST`). En los demás casos lo tienen que cerrar el cortafuegos de las máquinas y el router.

## Red y cifrado

- `GATE_ADDRESS` es la dirección completa de la comprobación: `http://gate.arena.svc.cluster.local:8000/check`.
- **Certificado**: los Ingress de las instancias no llevan `secretName`. Con `INGRESS_TLS_SECRET` puesto (o `INSTANCE_SCHEME=https`) usan la entrada `websecure`, y Traefik elige el certificado comodín por el nombre. Basta con que el Ingress comodín del gate lo declare en su `tls`, en el namespace `arena`. Así la clave privada nunca está junto a un reto.
- **La API necesita salir a Traefik y a los puertos TCP de los nodos**: antes de decir «listo» entra al reto por el mismo camino que un jugador. Si no puede, la instancia funciona igual, pero tarda 25 segundos más en darse por lista. El gate reconoce esa visita por un número de un solo uso (`X-Arena-Probe`) y no la cuenta.
- El Ingress comodín `*.retos.<dominio>` apunta al gate, puerto 8000. Los de las instancias tienen prioridad 1000 y ganan siempre.
- Para ver la IP real de cada jugador, el Service de Traefik necesita `externalTrafficPolicy: Local`.
- **UDP** usa los mismos puertos que TCP, y Kubernetes no da el mismo número a dos servicios. El cortafuegos tiene que abrir el rango en los dos. Nadie puede comprobar desde fuera que un puerto UDP escucha: la instancia se da por lista cuando su contenedor lleva 8 segundos en marcha.
- `TCP_PORT_RANGE` tiene que caber en el rango de NodePort del clúster y no incluir el puerto del registro.
- **Cada construcción ejecuta código de un autor** (las líneas `RUN`) en su propio pod. La red de `arena-builds` está cerrada: solo entra la API por el 1234 y solo se sale a DNS y al `mirror`. La salida a Internet la abre la API pod a pod, porque conoce las direcciones de los nodos que hay que excluir. El registro necesita contraseña, y ese pod no la tiene.
- Valkey necesita contraseña o una NetworkPolicy que solo deje pasar a CTFd, a la API y al gate.
- Kubernetes no permite limitar el número de procesos en cada pod: hay que ponerlo en los nodos (`--kubelet-arg=pod-max-pids=512` en k3s). Sin eso, una bomba fork se queda sin memoria dentro de su contenedor, pero antes puede agotar los procesos del nodo.
