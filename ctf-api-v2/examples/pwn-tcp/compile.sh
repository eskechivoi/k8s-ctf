#!/usr/bin/env bash
# Vuelve a compilar "torno" a partir de torno.c con un compilador fijo, sin instalar nada.
set -euo pipefail
cd "$(dirname "$0")"
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/reto" -w /reto \
  gcc:14.2.0-bookworm@sha256:b99b86a28812b1e6453a231a947dc43d76fe192788a12f344a9b568bf9f5d24c \
  gcc -O0 -static -no-pie -fno-stack-protector -Wl,--build-id=none -o torno torno.c
sha256sum torno
