@echo off
setlocal
rem Cambia esta ruta por la carpeta donde guardas tu musica.
set "MUSIC_DIR=%USERPROFILE%\Music"

rem Opcional: define tu propia clave de Last.fm como variable de entorno.
rem set "LASTFM_API_KEY=TU_CLAVE_DE_LASTFM"

rem Opcional: protege el servidor con una contrasena.
rem set "VINILO_PASSWORD=CAMBIA_ESTA_CONTRASENA"

rem Opcional: puerto HTTP (por defecto 8080).
rem set "PORT=8080"

python server.py
pause
