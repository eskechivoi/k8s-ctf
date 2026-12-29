# ctf-api-v2: la API de retos, aparte de la web

Convierte el ZIP de un reto en contenedores en marcha. Es una API interna (`api`), un portero (`gate`) por el que pasa cada visita a un reto y una sonda (`probe`) que mira desde cada máquina si se ven entre sí. Los tres salen de la misma imagen. El contrato está en [CONTRATO.md](CONTRATO.md); permisos, variables y red, en [rbac.md](rbac.md).

## Por dónde empezar a leer

| Fichero | Qué hace |
|---|---|
| `app/api.py` | Rutas y errores |
| `app/archive.py` | Descomprime sin fiarse del ZIP |
| `app/analyze.py`, `compose.py`, `dockerfile.py`, `guess.py` | Entienden el reto y explican lo que está mal |
| `app/flagfile.py`, `ignore.py` | Dónde acaba el fichero de la flag, para poner encima la de verdad |
| `app/spec.py` | Valida el `spec`. Nada llega al clúster sin pasar por aquí |
| `app/builds.py`, `buildkit.py`, `explain.py` | Cola de construcciones, BuildKit y errores en lenguaje llano |
| `app/workers.py` | La máquina de cada construcción: un pod que dura lo que ella |
| `app/registry.py` | Lleva las imágenes y la caché al registro, y las trae |
| `app/kubernetes.py`, `kube.py` | Vida de las instancias, leídas de una copia en memoria |
| `app/manifests.py` | Todo lo que aísla una instancia de las demás |
| `app/nodes.py` | Para qué sirve cada máquina, y en cuáles cae lo siguiente |
| `app/probe.py`, `connectivity.py` | Qué ve cada máquina, y cómo se cuenta |
| `app/reach.py` | Comprueba que se puede entrar antes de decir «lista» |
| `app/diagnose.py` | Por qué no arranca un reto |
| `app/gate.py`, `pages.py` | Límite, telemetría sin datos personales y páginas de aviso |
| `app/memory.py` | `BACKEND=memory`: lo mismo, simulado |

## Pruebas

```bash
# Rápidas, sin clúster (unos 10 segundos)
uv run --no-project --python 3.13 --with-requirements requirements-dev.in pytest -q
```

## Probarla sin Kubernetes

```bash
docker build -t ctf-api-v2 .
docker run --rm -p 127.0.0.1:8000:8000 -e BACKEND=memory -e ORCHESTRATOR_TOKEN=una-clave-de-mas-de-16 -e REDIS_URL=redis://host.docker.internal:6379 ctf-api-v2
```

Necesita un Valkey o un Redis. Simula construcciones e instancias.

## Instalarla

En un k3s 1.30 o posterior, con la imagen en un registro al que lleguen las máquinas:

```bash
helm install arena chart -n arena --create-namespace \
  --set domain=example.org,web.url=https://ctf.example.org,images.orchestrator=REGISTRO/ctf-api-v2:1 \
  --set tls.mode=secret,tls.secretName=mi-certificado \
  --set-json 'api.allowedNetworks=["10.47.0.10/32"]' --set-json 'challenges.allowedNetworks=["10.48.0.0/16"]'
```

`api.allowedNetworks` es quien puede llamar a la API (la máquina de la web), y `challenges.allowedNetworks`, quien puede abrir los retos (por ejemplo, una VPN). La clave está en el Secret `arena-secrets`, en `ORCHESTRATOR_TOKEN`.

## Reglas que no se ven a simple vista

- **El namespace es la ficha de la instancia**: de quién es, qué reto y cuándo acaba. Si se pierde Valkey se pierden registros de construcciones y contadores, no retos.
- **Todas las réplicas hacen el mismo trabajo a la vez**, y cada acción se puede repetir sin daño. No hay una réplica principal.
- **El pod de una construcción es del autor**: aunque dentro corra BuildKit, trata lo que devuelve como un fichero subido por un desconocido y no le des nunca una clave.
- **El id de una instancia es su contraseña**: no lo pongas en el nombre de ningún objeto, porque el DNS los enseña.
- **El orquestador no lee secretos ni entra en los contenedores.** Si una función nueva lo necesita, busca otra forma.
- **Todo mensaje de `errors.py`, `explain.py` y `diagnose.py` lo lee alguien que no sabe Kubernetes**: qué ha pasado y qué hacer.
- **Lo que un pod puede llevar está escrito dos veces**: en `manifests.py` y en las políticas de `chart/templates/instances.yaml`, que valen aunque alguien tome el control del orquestador. Cambia las dos.
- **Una barrera de más nunca deja un reto sin arrancar**: si falla con usuarios propios, se enciende sin ellos.
- **Los volúmenes con nombre** no se comparten: cada contenedor usa su propio disco, que dura lo que dura la instancia.
