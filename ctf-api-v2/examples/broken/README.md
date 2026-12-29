# Subidas mal hechas a propósito

Sirven para comprobar que la plataforma explica qué falla y cómo arreglarlo. No las publiques.

| Carpeta | Qué tiene mal | Cuándo debe avisar |
|---|---|---|
| `1-no-expose` | El `Dockerfile` no dice en qué puerto escucha la aplicación | Al analizar |
| `2-dockerfile-error` | `COPI` en lugar de `COPY` | Al analizar o al construir |
| `3-localhost-only` | La aplicación escucha en `127.0.0.1`, así que nadie puede llegar a ella | Al probarlo |
| `4-privileged` | Pide acceso total a la máquina | Al analizar |
| `5-crash` | El programa se cierra nada más arrancar | Al probarlo |
| `6-nothing-useful` | No hay ningún reto dentro | Al analizar |
