# Retos de ejemplo

Cinco retos pequeños y completos. Sirven para probar la plataforma y como plantilla: copia la carpeta que más se parezca a tu idea, cambia lo que quieras, comprímela en un ZIP y súbela desde el estudio.

| Carpeta | Qué es | Qué enseña |
|---|---|---|
| `web-redirect` | Web en Python con inicio de sesión | Un `Dockerfile` normal. Redirige `/` a `/login`, usa rutas absolutas y *cookies* para todo el sitio: funciona tal cual, sin adaptar nada |
| `web-database` | Web en Python con PostgreSQL | Dos contenedores en un `docker-compose.yml`. La web guarda la flag en una tabla al arrancar |
| `web-php` | Web en PHP con Apache | Leer la flag desde el fichero `/flag.txt` |
| `pwn-tcp` | Programa en C al que se entra con `nc` | Un reto de terminal, con ficheros para descargar |
| `crypto-static` | Mensaje cifrado | Un reto sin nada que desplegar: solo un fichero |

En cada carpeta:

- `challenge.yml`: nombre, descripción, puntos, pistas y flag. Es el formato de `ctfcli`, así que los retos que ya tengas sirven. Es opcional: también puedes rellenar todo en la web.
- `Dockerfile` o `docker-compose.yml`: cómo se arranca. Si te funciona con Docker en tu ordenador, funciona aquí.
- `solve.py`: resuelve el reto como lo haría un jugador. Los jugadores no lo ven.

## Tres reglas para un reto que se despliega

1. **Di en qué puerto escuchas** con `EXPOSE` en el `Dockerfile` (o `ports` en el `docker-compose.yml`).
2. **Escucha en `0.0.0.0`**, no en `127.0.0.1` ni en `localhost`. Con `127.0.0.1` solo podría entrar el propio contenedor.
3. **Lee la flag de la variable `FLAG` o del fichero `/flag.txt`** cada vez que arranque. La plataforma pone ahí la de cada participante. No la escribas en el código ni la dejes fijada al construir la imagen: así cada participante tiene una distinta y se nota si alguien la comparte.

## Cargar los ejemplos en la plataforma

```bash
CTF_URL=http://ctf.localhost:8080 CTF_ADMIN_USER=admin CTF_ADMIN_PASSWORD='…' examples/load.sh
```

Los sube por el mismo camino que usa el estudio. Puedes repetirlo: los que ya estén no se tocan.

## Probarlos sin la plataforma

```bash
examples/test.sh            # todos
examples/test.sh pwn-tcp    # solo uno
```

Construye cada reto con Docker, lo arranca con una flag al azar y comprueba que `solve.py` la consigue.

En `broken/` hay seis subidas mal hechas a propósito, para comprobar los avisos.
