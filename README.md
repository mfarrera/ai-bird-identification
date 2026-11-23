# TFG — Plataforma de videovigilància amb detecció d'ocells

Plataforma per gestionar càmeres, usuaris i comunitats, amb un pipeline
de detecció automàtica (moviment → YOLO → identificació d'espècie) a
partir del vídeo que publiquen els dispositius Edge.

## Arquitectura

```
Edge (YOLO local) ──RTSP──> Mediaserver (MediaMTX) ──HLS──> Frontend
       │                           │
       │ push detecció+imatge      │ auth webhook
       ▼                           ▼
    Backend (FastAPI) ───────── Postgres (Docker, dades persistents)
       │
       ▼
     RustFS (imatges/vídeos de deteccions)
```

Serveis a `docker-compose.yml`: **backend**, **mediaserver**, **edge**,
**rustfs**, **frontend**, **redis**, **worker-phase1**, **worker-phase2**,
**postgres**, **pgadmin**. Totes les dades (Postgres i RustFS) persisteixen
en volums de Docker entre reinicis.

El pipeline de detecció és asíncron amb dues cues de Redis (RQ):
`fase1` (YOLO — troba l'ocell i el retalla) i `fase2` (YOLO especialitzat
— identifica l'espècie concreta, 101 classes). El **backend** només
encua feina; qui la processa són **worker-phase1** i **worker-phase2**,
que poden escalar-se de forma independent.

## Requisits previs

- Docker Engine + el plugin de Compose v2 (`docker compose version` ha
  de funcionar; si dona "unknown command", cal instal·lar-lo manualment —
  veure [Notes](#notes--problemes-habituals))
- `ffmpeg` (per generar un vídeo de prova si no es disposa de material real)
- Python 3.10+ i `pip` (per al venv del backend, usat només per
  `pip install` — el backend en si corre dins de Docker)

---

## Primer cop (clonar el repo des de zero)

### 1. Base de dades

Postgres corre com un servei més de `docker-compose.yml` (`postgres`),
amb dades persistents en un volum de Docker (`postgres_data`) — no cal
instal·lar-lo ni configurar-lo a mà. La primera vegada que s'aixeca el
projecte, es crea buit i el backend hi aplica l'esquema automàticament
(veure [Migracions de la BBDD](#migracions-de-la-bbdd) més avall).

Credencials per defecte (definides a `docker-compose.yml`, pensades
només per a desenvolupament local — cal canviar-les si s'exposa això
en cap altre entorn): usuari `tfg`, contrasenya `tfg_dev_password`,
base de dades `tfgdb`.

### 2. Configuració del backend

```bash
cd apps/backend
cp .env.example .env
```

Per córrer-ho tot en un sol equip, només cal tocar:

- `SECRET_KEY`: cal posar-hi una cadena llarga i aleatòria (p. ex. amb
  `openssl rand -hex 32`).
- `SMTP_*`: només si es vol que funcionin els correus
  d'acceptació/denegació de càmeres.

La resta de valors (`DATABASE_URL`, `STREAM_BASE_URL`, `CLOUD_HOST`,
`S3_*`...) ja funcionen en local amb els valors per defecte. Només
es canvien si el cloud s'obre a altres equips (veure
[Desplegament en xarxa](#desplegament-en-xarxa-cloud-accessible-des-daltres-equips))
o si s'han canviat les credencials del pas 1 (llavors cal ajustar
`DATABASE_URL`).

### 3. Vídeo de prova per a l'Edge

Si no es disposa de material real d'ocells, es genera un vídeo sintètic (una caixa
movent-se, vàlid per provar el pipeline de moviment però YOLO no el
classificarà com a "bird"):

```bash
chmod +x infra/scripts/generate_test_video.sh
./infra/scripts/generate_test_video.sh
```

Això crearà `apps/edge/media/sample.mp4`. Alternativament, s'hi pot posar el
propi vídeo amb aquest mateix nom, o muntar una webcam real seguint les
notes del `apps/edge/README.md`.

### 4. Aixecar-ho tot

```bash
docker compose up --build
```

Això construeix i aixeca **tots** els serveis (backend, mediaserver,
edge, rustfs, frontend, redis, worker-phase1, worker-phase2, postgres,
pgadmin). La primera vegada trigarà una mica (el backend instal·la
dependències i l'edge/workers instal·len YOLO/PyTorch, que pesen).

En el log del backend es veu que aplica les migracions
inicials de l'esquema (`[migrations] Aplicant 0001_initial_schema.sql...`,
`0002_...`, `0003_...`).

### 5. Accessos

| Servei | URL |
|---|---|
| Frontend | http://localhost:5173 |
| Backend (Swagger) | http://localhost:8000/docs |
| Mediaserver (HLS) | http://localhost:8888 |
| RustFS (consola web) | http://localhost:9001 (usuari `minioadmin` / contrasenya `minioadmin123`) |
| Postgres | `localhost:5432` (usuari `tfg` / contrasenya `tfg_dev_password` / BBDD `tfgdb`) |
| pgAdmin | http://localhost:5050 (usuari `admin@ocellwatch.com` / contrasenya `admin_dev_password`) |

### 6. Administrar la BBDD amb pgAdmin

`pgadmin` és un servei més de `docker-compose.yml`, ja apuntant al
`postgres` del projecte. Un cop aixecat (`docker compose up -d pgadmin`
si no es vol aixecar tot), s'hi entra a http://localhost:5050 amb
`admin@ocellwatch.com` / `admin_dev_password` 

Per registrar el servidor de Postgres dins de pgAdmin (nomes cal la
primera vegada): botó dret sobre "Servers" -> Register -> Server. A la
pestanya "General" es posa un nom qualsevol (p. ex. "TFG"). A la
pestanya "Connection":

| Camp | Valor |
|---|---|
| Host name/address | `postgres` (nom del servei, no `localhost`) |
| Port | `5432` |
| Maintenance database | `tfgdb` |
| Username | `tfg` |
| Password | `tfg_dev_password` |

### 7. Aturar-ho

```bash
docker compose down
```

(les dades de Postgres i RustFS viuen en volums de Docker — sobreviuen
a `docker compose down`. Per esborrar-les del tot, es pot fer `docker compose
down -v`, però amb compte: això esborra les dades reals.)

---

## Actualitzar el projecte (`git pull`)

Un cop el projecte ja està muntat, per agafar canvis nous
normalment només cal:

```bash
git pull
docker compose up -d --build
```

- `--build` reconstrueix només les imatges els fitxers de les quals
  han canviat (Docker cacheja per capes: si només has tocat
  `main.py`, per exemple, triga segons, no minuts) — és segur deixar-lo
  sempre encara que no se sàpiga què ha canviat.
- Les migracions de BBDD noves (fitxers nous a
  `apps/backend/migrations/`) **s'apliquen soles**: cada vegada que
  arrenca el contenidor del backend, executa
  `apps/backend/run_migrations.py`, que compara contra la taula
  `schema_migrations` i només aplica els fitxers que encara no
  constaven com a aplicats. No cal (ni s'ha de) executar cap SQL a mà.
- Si `docker-compose.yml` ha afegit un servei nou (com va passar amb
  `worker-phase2`), el mateix `docker compose up -d --build` ja el
  construeix i l'aixeca; no cal cap pas extra.

## Estructura del projecte

```
apps/
  backend/         FastAPI + psycopg, connecta a Postgres (Docker)
                    + workers RQ (fase1/fase2) i les seves migracions
  frontend/        React + Vite
  mediaserver/     MediaMTX (RTSP -> HLS), autenticació delegada al backend
  edge/            Captura + YOLO local + publicació RTSP + enviament de deteccions
  model-ia-cloud/  Pesos dels models del cloud (yolov8n.pt, bestgen.pt)
infra/
  scripts/         Utilitats (p. ex. generar vídeo de prova)
```

## Com arriben els workers a la BBDD (`DB_HOST_OVERRIDE`)

El **backend** corre amb `network_mode: host`, així que dins seu
`localhost` és literalment el host — el `DATABASE_URL` de
`apps/backend/.env` (amb `localhost`) funciona tal qual.

Els **workers** (`worker-phase1`, `worker-phase2`) **no** fan servir
`network_mode: host` — corren a la xarxa normal de Docker, aïllats. Si
hi intentessin connectar a `localhost:5432`, apuntarien al propi
contenidor del worker, no a Postgres (encara que Postgres també corri
en un contenidor: cada contenidor és una xarxa aïllada, no es veuen
entre ells per `localhost`). Per això necessiten `host.docker.internal`
(el nom que Docker resol a la IP del host) en comptes de `localhost`.

En lloc d'escriure una `DATABASE_URL` diferent (amb usuari/contrasenya
hardcodejats) al `docker-compose.yml` — que es puja a git i trencaria
per a qualsevol altra persona amb credencials diferents  —
els workers reben només:

```yaml
DB_HOST_OVERRIDE: host.docker.internal
```

I `apps/backend/database.py` fa aquesta substitució en temps
d'execució:

```python
DB_HOST_OVERRIDE = os.getenv("DB_HOST_OVERRIDE")
if DB_HOST_OVERRIDE and DATABASE_URL:
    DATABASE_URL = re.sub(r"@[^:/@]+:", f"@{DB_HOST_OVERRIDE}:", DATABASE_URL, count=1)
```

Això canvia només la part de l'amfitrió de la URL (el que hi ha entre
`@` i `:`), mantenint l'usuari i la contrasenya que ja hi ha a `.env`
intactes. Resultat:

- El **backend** no defineix `DB_HOST_OVERRIDE` → `DATABASE_URL` es fa
  servir tal qual (amb `localhost`).
- Els **workers** sí la defineixen → en temps d'execució acaben usant
  la mateixa `DATABASE_URL` del `.env` però amb
  `host.docker.internal` en lloc de `localhost`.
- Si algú clona el repo amb un `DATABASE_URL` diferent (altre
  usuari/contrasenya/BBDD), li funciona igual sense tocar res: només
  es canvia l'amfitrió, mai les credencials.

Pel mateix motiu, els workers també sobreescriuen `S3_ENDPOINT:
rustfs:9000` (nom del servei dins la xarxa de Docker) en comptes del
`localhost:9000` que fa servir el backend.

## Migracions de la BBDD

Cal crear un fitxer nou a `apps/backend/migrations/`, numerat en ordre
(`0004_el-que-sigui.sql`). És SQL normal — no cal que sigui idempotent,
el sistema garanteix que cada fitxer s'executa com a molt un cop per
BBDD (ho porta el compte la taula `schema_migrations`). S'aplica sol la
propera vegada que arranqui el contenidor del backend (veure
[Actualitzar el projecte](#actualitzar-el-projecte-git-pull)).

## Desplegament en xarxa (cloud accessible des d'altres equips)

Aquest apartat explica com fer accessible el cloud (backend, frontend,
mediaserver, Postgres, RustFS i workers) des d'altres equips de la mateixa
xarxa. No cal domini: n'hi ha prou amb la IP de l'equip on corre el
cloud, que s'anomena `IP_CLOUD` (per exemple `192.168.1.50`). Tot va per
HTTP; per a un desplegament públic amb domini i HTTPS caldria a més un
proxy invers.

### Resum: què cal canviar segons el tipus de desplegament

| Tipus | Què cal fer |
|---|---|
| **Un sol equip** (desenvolupament) | Només `SECRET_KEY` (i `SMTP_*` si es volen correus), pas 2 de "Primer cop". La resta ja funciona per defecte. |
| **Xarxa local amb IP** (altres equips o el mòbil) | Els passos d'aquest apartat: `STREAM_BASE_URL`, `CLOUD_HOST` i `S3_ENDPOINT` amb `IP_CLOUD`, ports oberts i reconstruir. |
| **Públic amb domini i HTTPS** | Tot el de l'opció anterior però amb el domini en lloc de la IP, més un proxy invers amb HTTPS. Abans de publicar-ho, cal canviar les credencials per defecte (Postgres `tfg_dev_password`, RustFS `minioadmin123`, pgAdmin), posar una `SECRET_KEY` pròpia i restringir el CORS del backend, que ara accepta qualsevol origen. |

### Quina adreça va a cada lloc

Regla: tot el que passa pel navegador d'un usuari o per un dispositiu
d'un altre equip ha de portar `IP_CLOUD`. El que passa només entre
contenidors del mateix equip no canvia.

| Què | On es configura | Qui la fa servir | En local | En xarxa |
|---|---|---|---|---|
| API del backend | Automàtic: el frontend fa servir la IP des d'on s'obre la web (`window.location.hostname`, port 8000) | Navegador | `localhost` | No cal canviar res |
| `STREAM_BASE_URL` | `apps/backend/.env` | Navegador (vídeo HLS) | `http://localhost:8888` | `http://IP_CLOUD:8888` |
| `S3_ENDPOINT` | `apps/backend/.env` (descomentar) | Navegador i backend (URLs signades de les imatges) | `localhost:9000` | `IP_CLOUD:9000` |
| `CLOUD_HOST` | `apps/backend/.env` | Només el text del correu de càmera acceptada | `localhost` | `IP_CLOUD` |
| `DATABASE_URL`, `REDIS_URL`, `S3_ENDPOINT` dels workers, `DB_HOST_OVERRIDE`, `authHTTPAddress` de `mediamtx.yml` | `docker-compose.yml`, `.env`, `mediamtx.yml` | Contenidors entre ells | — | **No canvien** |

### Passos

1. **Trobar `IP_CLOUD`** (`ipconfig` a Windows, `ip a` a Linux). Convé
   reservar-la al router perquè no canviï.

2. **Obrir els ports al tallafocs** de l'equip del cloud: 5173 (web),
   8000 (API), 8888 (vídeo) i 9000 (imatges). El 8554 (RTSP) només cal
   si un dispositiu extern ha de publicar vídeo directament. No s'han d'exposar
   mai el 5432, 6379, 9001 ni 5050.

3. **Només si l'equip del cloud és Windows amb Docker dins de WSL2**: els
   ports de WSL no són visibles des de la xarxa i cal reenviar-los. En
   PowerShell com a administrador, amb la IP de WSL (`wsl hostname -I`):

   ```powershell
   netsh interface portproxy add v4tov4 listenport=8000 listenaddress=0.0.0.0 connectport=8000 connectaddress=<IP_WSL>
   ```

   Es repeteix la línia per als ports 5173, 8888, 9000 (i 8554 si cal), i
   s'obren al tallafocs (afegint el 8554 a `-LocalPort` si s'ha reenviat):

   ```powershell
   New-NetFirewallRule -DisplayName "Aviari" -Direction Inbound -Protocol TCP -LocalPort 5173,8000,8888,9000 -Action Allow
   ```

4. **Editar `apps/backend/.env`** (descomentar `S3_ENDPOINT`, que a
   `.env.example` ve comentat):

   ```env
   STREAM_BASE_URL=http://IP_CLOUD:8888
   CLOUD_HOST=IP_CLOUD
   S3_ENDPOINT=IP_CLOUD:9000
   ```

   El `.env` es copia a la imatge en construir-la, així que cal
   reconstruir el cloud. S'aixeca sense el servei `edge` d'aquest compose,
   que només serveix per provar-ho tot en un sol equip:

   ```bash
   docker compose up -d --build --scale edge=0
   ```

5. **Crear i acceptar una càmera** des de la web. El token de publicació es
   genera en acceptar-la. Si no hi ha SMTP configurat, es pot llegir de
   la base de dades:

   ```bash
   docker compose exec postgres psql -U tfg -d tfgdb -c "select id, publish_token from camera;"
   ```

### Comprovacions

- Des d'un altre equip: `curl http://IP_CLOUD:8000/docs` ha de mostrar la
  documentació del backend. Si falla, el problema és de xarxa o
  tallafocs.
- Des d'un altre equip o el mòbil: `http://IP_CLOUD:5173` ha de carregar
  el login. Pujar una imatge: si la miniatura es veu, les URLs signades
  funcionen des de fora.

### Notes

- Cal accedir sempre amb la mateixa IP: no s'han de barrejar `localhost` i `IP_CLOUD`
  des del mateix navegador.
- La IP de WSL canvia en reiniciar: cal repetir els `netsh` del pas 3.
- Si canvia `IP_CLOUD`, cal repetir el pas 4.

## Notes / problemes habituals

- **`docker compose` no és una ordre reconeguda**: als repositoris
  d'Ubuntu no sempre hi ha el plugin de Compose v2. Cal instal·lar-lo a mà:
```bash
  mkdir -p ~/.docker/cli-plugins
  curl -SL https://github.com/docker/compose/releases/latest/download/docker-compose-linux-x86_64 -o ~/.docker/cli-plugins/docker-compose
  chmod +x ~/.docker/cli-plugins/docker-compose
```
- **`permission denied` al soquet de Docker**: l'usuari no és al
  grup `docker` — `sudo usermod -aG docker $USER` i tornar a iniciar
  sessió (o `newgrp docker`).
- **Carpetes creades per Docker com a `root`** (p. ex.
  `apps/edge/media`, `models`, `crops` si mai les crea Docker abans que
  l'usuari): `sudo chown -R $USER:$USER apps/edge/media apps/edge/models apps/edge/crops`.
- Els `.dockerignore` de `apps/backend`, `apps/edge` i `apps/frontend`
  exclouen `venv/`/`node_modules/` del build — no cal (ni convé) que hi
  siguin, el propi `Dockerfile` instal·la les dependències dins del
  contenidor.
