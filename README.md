# Plex Trivia (v0.1.1)

A self-hosted movie-still trivia MVP for a Plex library. It imports movie metadata from Plex, extracts still frames with FFmpeg, and serves a browser-based multiple-choice game.

The application is **platform-independent**. It does not call TrueNAS APIs and does not require TrueNAS-specific libraries. TrueNAS is simply one supported Docker host.

## Repository vs. instance configuration

Keep these concerns separate:

- **Git repository / Docker image:** application source, dependencies, Dockerfile, generic Compose definition, and documentation.
- **Your Docker host:** Plex URL, Plex token, media mount path, port, and persistent application data.
- **GHCR:** a built image containing the application, never your Plex token, media, database, or host paths.

Do not commit `.env` or `compose.override.yaml`. Both are ignored by `.gitignore`.

## Files

- `Dockerfile` builds the application image.
- `compose.yaml` is the portable deployment template and pulls a published image.
- `.env.example` documents the instance-specific variables. Copy it to `.env` and edit the local copy.
- `compose.override.yaml.example` is an optional developer override for building from source. Copy it to `compose.override.yaml`; that local file is gitignored.

## Requirements

- Docker Engine with the Compose plugin, or a Docker-compatible app manager such as TrueNAS SCALE Custom App.
- Plex Media Server reachable from the container.
- A Plex token.
- Read-only access to the same movie directory Plex uses.

## Deploy with Docker Compose

1. Clone or unpack this repository on the Docker host.
2. Copy `.env.example` to `.env`.
3. Edit `.env` locally. Set `PLEX_URL`, `PLEX_TOKEN`, `PLEX_MEDIA_HOST_PATH`, and `PLEX_PATH_PREFIX`.
4. Set `PLEX_TRIVIA_IMAGE` to the actual published GHCR image and tag once it has been published. The sample value is a placeholder, not a published image.
5. Start the app:

   ```bash
   docker compose up -d
   ```

6. Open `http://<DOCKER-HOST-LAN-IP>:${TRIVIA_PORT:-8095}`.

### Media path mapping

`PLEX_MEDIA_HOST_PATH` is the host directory mounted into the container at `/media` (read-only). `PLEX_PATH_PREFIX` is the corresponding path prefix Plex reports in its API. These may differ.

Example: Plex reports `/mnt/pool1/media/Movies/Film.mkv`, and the Docker host directory `/mnt/pool1/media` contains the files. Set:

```dotenv
PLEX_MEDIA_HOST_PATH=/mnt/pool1/media
PLEX_PATH_PREFIX=/mnt/pool1/media
MEDIA_PATH_PREFIX=/media
```

The container then reads that movie as `/media/Movies/Film.mkv`.

If Plex reports a different path, set `PLEX_PATH_PREFIX` to that Plex-side prefix while keeping `PLEX_MEDIA_HOST_PATH` pointed at the corresponding host directory.

### Build locally instead of pulling an image

For development, copy the optional override and build:

```bash
cp compose.override.yaml.example compose.override.yaml
cp .env.example .env
# Edit .env, then:
docker compose up -d --build
```

Compose automatically merges `compose.override.yaml` with `compose.yaml`. The override and `.env` remain local and are not committed.

## Deploy through TrueNAS Apps

Use the TrueNAS **Custom App** workflow and specify the published container image. Configure the same settings through the app form:

- Container port `8000`; publish it on a host port such as `8095`.
- Environment variables: `PLEX_URL`, `PLEX_TOKEN`, `PLEX_PATH_PREFIX`, `MEDIA_PATH_PREFIX`, `DATABASE_PATH`, and `FRAME_DIR`. Extraction tuning is configured in the app's Settings page.
- Persistent host dataset mounted at `/app/data`.
- Host movie directory mounted at `/media` with read-only access.

For the media mapping, set `PLEX_PATH_PREFIX` to the path Plex reports and `MEDIA_PATH_PREFIX=/media`. `PLEX_MEDIA_HOST_PATH` is only used by the Compose template; in the TrueNAS app form, configure the host path directly in the storage mapping.

The GHCR image must exist before TrueNAS can pull it. Publishing automation and the actual GHCR package are not included in this source archive yet.

## Plex setup and importing

1. Open **Setup & Admin**.
2. Select **Test Plex connection**. It lists movie library section IDs.
3. Select **Scan movie library**.
4. When the scan completes, select **Extract more stills**. Each batch processes up to the configured movies-per-batch count and brings eligible movies up to the configured stills-per-movie maximum.
5. Configure stills per movie, auto-extraction threshold, batch size, and cooldown on the in-app **Settings** page. Defaults are 3 stills per movie, 5 unused stills before auto-extraction, 25 movies per batch, and a 10-minute cooldown. These values are saved in the persistent app database, so they survive restarts.

Each still is shown once per cycle before the game starts another randomized cycle. Automatic extraction requires valid Plex-to-container media path mapping and a readable media mount. The first extraction batch may take a while; progress is visible in the admin page.

## Notes and limitations in v0.1.1

- Solo, multiple-choice movie-still trivia only.
- At least four movies and one extracted still are required.
- Frame extraction is sampled between approximately 8% and 88% of each movie's duration. It does not yet detect credits, black frames, logos, or spoilers intelligently.
- The quiz currently awards 100 points per correct answer; no timer or persistent player profiles yet.
- Metadata and extracted stills are stored in the persistent `/app/data` volume.
- The service is intended for a trusted home LAN. It has no user authentication and should not be exposed directly to the internet.
- Media access is read-only. Plex is never modified.

## Plex token security

Treat the Plex token like a password. Keep it in the local `.env` file or your app manager's secret/environment configuration. Do not commit it, put it in the Dockerfile, or bake it into an image. Avoid posting it in screenshots or support logs.
