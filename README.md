# Plex Trivia (v0.2.1)

A self-hosted movie-still trivia app for a Plex library. It imports movie metadata from Plex, generates a still on demand with FFmpeg for each question, and serves solo or local multiplayer games in a browser. Generated stills are sent directly to the browser and are not saved by the app.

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
- Environment variables: `PLEX_URL`, `PLEX_TOKEN`, `PLEX_PATH_PREFIX`, `MEDIA_PATH_PREFIX`, and `DATABASE_PATH`. Generated stills are not stored, so no frame-directory setting is needed.
- Persistent host dataset mounted at `/app/data`.
- Host movie directory mounted at `/media` with read-only access.

For the media mapping, set `PLEX_PATH_PREFIX` to the path Plex reports and `MEDIA_PATH_PREFIX=/media`. `PLEX_MEDIA_HOST_PATH` is only used by the Compose template; in the TrueNAS app form, configure the host path directly in the storage mapping.

The GHCR image must exist before TrueNAS can pull it. Publishing automation and the actual GHCR package are not included in this source archive yet.

## Plex setup and importing

1. Open **Setup & Admin**.
2. Select **Test Plex connection**. It lists movie library section IDs.
3. Select **Scan movie library**.
4. Start a game. The app chooses a random playable movie that has not appeared in the current cycle, generates one still from its media file with FFmpeg, and returns it directly to the browser. The generated image is not written to disk.

Each non-excluded playable movie appears once per cycle. When every eligible movie has been attempted, a new randomized cycle begins. A movie remains counted as attempted even if its file is missing or FFmpeg cannot render it, so a bad media entry won’t repeatedly stall the cycle. A new question can take a few seconds while FFmpeg seeks and extracts a still; media path mapping must be correct and files readable from the container.

The admin page lists Plex collections after a library scan. Select collections to exclude their movies from both questions and answer choices; these selections are stored with the app data. Plex genres and release years are imported during the scan to prefer distractors with a matching genre and a release year within 8 years, then relax the match if the library is too small.

## Play together

1. Open the app on the TV, select **Play together**, and create a room.
2. On each phone, open the same app address, select **Play together**, enter the room code and a player name.
3. Start the game from the TV. The still and answer options appear on the TV; players submit their guesses on their phones.
4. Each round accepts answers for up to 30 seconds. Once everyone has answered, the answer is revealed early; otherwise the timer reveals it when it expires. Each correct guess earns 100 points, and the TV host starts the next round.

Multiplayer rooms and scores live in the running app process. They are lost when the app restarts, and the room host and players must stay connected to the same app instance on the home network. Rooms support up to 20 players. This mode uses one-second polling rather than a persistent realtime connection.

## Notes and limitations in v0.2.1

- At least four eligible, non-excluded movies are required. Solo scores are local to the browser; multiplayer rooms and scores are temporary.
- Only movies with a readable mounted path and known duration of at least 60 seconds can be selected.
- Still selection is sampled between approximately 8% and 88% of movie duration. It does not detect credits, black frames, logos, or spoilers intelligently.
- Solo play awards 100 points per correct answer and has no timer. Multiplayer rounds reveal when everyone answers or after 30 seconds; persistent player profiles are not implemented.
- Movie metadata and game-cycle history are stored in `/app/data`. Existing frame files and records from older versions are retained but are no longer used for gameplay.
- The service is intended for a trusted home LAN. It has no user authentication and should not be exposed directly to the internet.
- Media access is read-only. Plex is never modified.

## Plex token security

Treat the Plex token like a password. Keep it in the local `.env` file or your app manager's secret/environment configuration. Do not commit it, put it in the Dockerfile, or bake it into an image. Avoid posting it in screenshots or support logs.
