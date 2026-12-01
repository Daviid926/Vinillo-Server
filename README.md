# Vinilo Server

Tu propio reproductor de música en la red local: el ordenador guarda la biblioteca y la sirve a navegadores de móvil, PC y tablet.

## Características

- Biblioteca musical organizada por carpetas, artistas y álbumes.
- Búsqueda, cola de reproducción, favoritos y listas.
- Reproducción aleatoria, radio de canciones parecidas y temporizador.
- Letras sincronizadas y compatibilidad con archivos `.lrc` y `.txt`.
- Interfaz adaptable a móvil y escritorio.
- Integración opcional con Last.fm y normalización de volumen mediante FFmpeg.

## Desarrollo del proyecto

Vinilo Server ha sido desarrollado mediante **vibe coding**, utilizando herramientas de inteligencia artificial como apoyo durante la programación. El proceso ha estado **supervisado por el autor**, que ha dirigido el desarrollo, definido las funcionalidades y revisado y probado el resultado.

La asistencia de IA no sustituye la responsabilidad del autor sobre las decisiones, el mantenimiento y las contribuciones que se incorporen al proyecto.

## Requisitos

- Python 3.9 o superior.
- Una carpeta con archivos de música compatibles: MP3, FLAC, WAV, OGG, OGA, M4A, AAC, OPUS o WEBA.
- FFmpeg es opcional y solo se necesita para la normalización de volumen.

## Instalación

Clona el repositorio y entra en su carpeta:

```bash
git clone https://github.com/USUARIO/REPOSITORIO.git
cd REPOSITORIO
python -m pip install -r requirements.txt
```

En Linux/macOS, si tu comando `python` apunta a Python 2 o no existe, usa `python3`.

## Configuración y arranque

### Windows

1. Abre `iniciar.bat`.
2. Cambia `MUSIC_DIR` por la ruta de tu biblioteca musical.
3. Guarda el archivo y ejecútalo.

### Linux/macOS

1. Abre `iniciar.sh`.
2. Cambia `MUSIC_DIR` por la ruta de tu biblioteca musical.
3. Ejecuta:

```bash
bash iniciar.sh
```

También puedes arrancar el servidor directamente indicando la carpeta:

```bash
python server.py "/ruta/a/tu/musica"
```

Al arrancar, el servidor muestra la dirección local y el puerto (por defecto `8080`). Abre esa dirección desde otro dispositivo conectado a la misma red.

## Variables de entorno

| Variable | Uso | Valor predeterminado |
|---|---|---|
| `MUSIC_DIR` | Carpeta de música | `./musica` |
| `PORT` | Puerto HTTP | `8080` |
| `VINILO_PASSWORD` | Contraseña HTTP básica; vacía desactiva la autenticación | Vacía |
| `LASTFM_API_KEY` | Clave API personal de Last.fm | Vacía |
| `LYRICS_ONLINE` | Consultar LRCLIB (`0` para desactivar) | `1` |
| `SCAN_INTERVAL` | Segundos entre escaneos; `0` desactiva el escaneo periódico | `30` |
| `LOUDNESS_TARGET` | Objetivo de normalización en LUFS | `-14` |
| `NORM_CACHE_GB` | Límite aproximado de caché normalizada en GB | `5` |
| `NORMALIZE_PRERENDER` | Preparar normalizaciones en segundo plano (`1`/`0`) | `0` |
| `FFMPEG` | Ruta al ejecutable de FFmpeg | Detección automática |

`iniciar.bat` e `iniciar.sh` contienen ejemplos comentados para las variables opcionales. No publiques claves API, contraseñas ni rutas privadas.

## Seguridad y privacidad

- El servidor está pensado para una red local o una VPN privada.
- **No expongas directamente el puerto del servidor a Internet ni abras el puerto en el router.** Para acceso remoto, utiliza una VPN de confianza.
- Configura `VINILO_PASSWORD` si otras personas pueden acceder a la red.
- La contraseña no sustituye HTTPS. Para utilizar controles multimedia del sistema en algunos dispositivos iOS puede ser necesario acceder mediante HTTPS.
- No incluyas tu biblioteca musical, listas personales ni cachés en el repositorio. Git los ignora mediante `.gitignore`.

## Datos generados

Al utilizar la aplicación se pueden crear archivos locales como `library_cache.json`, `playlists.json`, `genres_cache.json`, `loudness_cache.json`, además de las carpetas `lyrics_cache/` y `norm_cache/`. Contienen datos derivados de tu biblioteca o preferencias y están excluidos de Git.

## Dependencias

Instaladas desde `requirements.txt`:

- Flask
- Mutagen
- Waitress
- Pillow

## Licencia

Este proyecto se distribuye bajo **GNU Affero General Public License v3.0 only
(AGPL-3.0-only)**.

- Consulta el archivo [`LICENSE`](LICENSE) o el [texto oficial de la AGPL-3.0](https://www.gnu.org/licenses/agpl-3.0.html).
- Puedes usar, estudiar, modificar y redistribuir el proyecto conforme a sus condiciones.
- Si distribuyes una versión modificada, debes conservar los avisos correspondientes y aplicar los requisitos de la licencia.
- Si ofreces una versión modificada para interactuar con usuarios a través de una red, la sección 13 de la AGPL-3.0 exige ofrecer a esos usuarios acceso al código fuente correspondiente de esa versión, sin coste.
- La licencia incluye exclusión de garantía y limitación de responsabilidad en los términos que permite la ley.

**Identificador SPDX:** `AGPL-3.0-only`

Antes de publicar, asegúrate de que tienes los derechos necesarios sobre todo el código y los recursos incluidos. Comprueba también las licencias de las dependencias y de cualquier recurso de terceros.
