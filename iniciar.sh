#!/usr/bin/env bash
# Cambia esta ruta por la carpeta donde guardas tu musica.
export MUSIC_DIR="$HOME/Music"

# Opcional: define tu propia clave de Last.fm como variable de entorno.
# export LASTFM_API_KEY="TU_CLAVE_DE_LASTFM"

# Opcional: protege el servidor con una contrasena.
# export VINILO_PASSWORD="CAMBIA_ESTA_CONTRASENA"

# Opcional: puerto HTTP (por defecto 8080).
# export PORT=8080

python3 server.py
