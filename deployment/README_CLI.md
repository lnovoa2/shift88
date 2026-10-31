# shift88 — CLI y dashboard

shift88 se opera mediante la CLI `mg` y el dashboard web. El asistente de configuración se mantiene como wizard de terminal (`make wizard` o `sem-wizard`).

## Estructura

Los ficheros especificos de despliegue estan centralizados en `deployment/`:

```text
deployment/
├── README_CLI.md
├── docker-compose.yml
├── k8s-secret.yaml.example
├── logrotate.sem
└── runtime.cloud.example.yaml
```

Se mantienen en raiz los puntos de entrada estandar: `Dockerfile`, `mg`, `install.sh` y `scripts/mg.py`.

## Construir La Imagen

Desde la raiz del repo (la imagen canonica es `sem:latest`):

```bash
docker build -t sem:latest .
```

Construir y levantar el servicio dashboard soportado:

```bash
docker compose -f deployment/docker-compose.yml up -d --build mg
```

La imagen incluye CodeGraph y GitHub Copilot CLI. Los índices independientes legacy y destino se guardan en las rutas configuradas por `SEM_LEGACY_GRAPH_ROOT` y `SEM_TARGET_GRAPH_ROOT`.

### Portabilidad y contenido de la imagen

El Dockerfile soporta Linux `amd64` (Intel/AMD) y `arm64` (Apple Silicon/ARM).
En macOS y Windows se necesita Docker Desktop u otro motor de contenedores Linux;
no es una imagen de contenedores Windows ni soporta equipos de 32 bits.
El dashboard se compila en una etapa separada y solo sus assets finales pasan a
runtime. GitHub Copilot CLI y CodeGraph se instalan con lockfile y con sus binarios
nativos para cada arquitectura, sin incluir los de otros sistemas.
Se mantienen Python, Node/npm/pnpm, JDK 25 y Maven porque las migraciones deben
poder compilar y validar el backend y el frontend generados.

La imagen no incorpora `.env`, claves SSH, indices, entradas/salidas ni la
configuracion activa del desarrollador. Arranca con un proyecto sin repositorios
y publicacion Git deshabilitada. Compose puede reemplazar esos defaults con los
archivos del workspace: revisalos antes de ejecutar una migracion.

Prueba local, sin credenciales ni datos reales:

```bash
docker run -d --name sem-demo -p 127.0.0.1:8080:8080 \
  -e SEM_AUTO_ORDER_ON_STARTUP=0 sem:latest
docker logs sem-demo
docker stop sem-demo
docker rm sem-demo
```

Este modo es desechable. Para conservar la configuracion y los datos utiliza los
montajes de Compose. Para importar por SSH debes proporcionar claves o un agente
al contenedor; no se heredan automaticamente los del host. Conecta GitHub Copilot y configura la
autenticacion del dashboard antes de exponer el servicio a otros equipos.

Para usar el workspace de este repositorio en lugar de una demo vacia:

```bash
MG_WORKSPACE="$PWD" MG_CONFIG="$PWD/orchestration/runtime.config.yaml" \
  docker compose -f deployment/docker-compose.yml up -d --build mg
```

El Setup consulta el directorio montado como `/app/input/documentation`, no
cualquier `input/documentation` del host. Muestra esa ruta y actualiza el estado
mientras permanece abierto; el dashboard recarga los modulos periodicamente
sin perder la seleccion vigente. Los documentos nuevos necesitan validacion
para generar el indice de modulos; detectarlos no inicia una migracion.

La importacion Git exige `code/` y `db/`. La documentacion puede estar en
`documentation/` de la rama o aportarse por separado en `input/documentation`.
Si ya hay documentos locales, Setup solicita conservarlos, reemplazarlos por
los de Git o cancelar. La API exige `documentation_policy: "keep" | "replace"`
cuando ambas fuentes contienen documentos. Antes de copiar se comprueba la
estructura y que la fuente elegida tenga documentos procesables; una carpeta
con solo `.gitkeep` no sustituye la documentacion local.

**Validate documentation** ejecuta dos fases: validacion/indexacion y ordenacion
de modulos por el analista. Start permanece bloqueado hasta que ambas terminan;
el dialogo muestra actividad, fase y progreso. La ordenacion puede esperar una
respuesta del modelo sin que aumente el porcentaje; no se simula progreso.
Clone muestra el avance que comunica Git y despues el numero de archivos
importados. Los fallos de validacion u ordenacion se muestran como errores, no
como operaciones finalizadas correctamente.

Compose monta `${SSH_DIR:-~/.ssh}` en `/home/sem/.ssh-host:ro`. El entrypoint de
la imagen copia ese montaje al usuario del contenedor, aplica permisos `700/600`
y falla con un mensaje explicito si no puede prepararlo. Tambien funciona con
`docker run --mount type=bind,src="$HOME/.ssh",dst=/home/sem/.ssh-host,readonly ...`.
Se respeta `~/.ssh/config`, incluidos alias, puertos e identidades personalizadas.
Las rutas absolutas de `IdentityFile`, `Include` y comandos proxy deben ser
validas **dentro del contenedor**: usa rutas `~/.ssh/...` o una configuracion
especifica mediante `SSH_DIR`. Las claves cifradas requieren un agente SSH
accesible por `SSH_AUTH_SOCK`; el dashboard no solicita passphrases.

Para distribuir **una etiqueta que seleccione automaticamente la arquitectura**,
publica un manifiesto multiplataforma con Buildx en tu registro:

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -t REGISTRY/sem:0.2.0 --push .
```

Sustituye `REGISTRY` por tu registro y autentica Docker en el antes de publicar.
`docker build -t sem:latest .` solo construye para la arquitectura local.

## Instalar `mg` Y Preparar El Workspace De Usuario

El wrapper `mg` ejecuta siempre los comandos mediante Docker cuando se ejecuta en el host. Via recomendada (servidor Linux, por usuario):

```bash
./install.sh --build-image     # omite --build-image si sem:latest ya existe
mg doctor
```

Opciones: `--workspace PATH`, `--config PATH`, `--image NAME`, `--bin-dir DIR` (o `SEM_BIN_DIR`), `--build-image`, `--skip-logrotate`.

El instalador:

1. Elige el workspace: `--workspace`, `$MG_WORKSPACE`, el valor ya guardado del usuario, `/opt/sem/users/$USER` si existe `/opt/sem/users` o, por defecto, `~/.sem/workspace`. Si el directorio requiere permisos de administrador usa `sudo` solo para crearlo y asignarlo al usuario.
2. Crea `input/{code,db,documentation}`, `output/` y `state/`, y copia `deployment/runtime.cloud.example.yaml` a `$workspace/runtime.config.yaml` (modo 600) solo si no existe.
3. Persiste la seleccion en la config CLI por usuario `~/.config/sem/cli.env` (respeta `XDG_CONFIG_HOME`; ruta alternativa con `SEM_CLI_CONFIG`), formato `KEY=VALUE` con `MG_WORKSPACE`, `MG_CONFIG` y `MG_IMAGE`. No modifica el `.env` compartido del repo.
4. Enlaza `mg` en `/usr/local/bin` (o en `--bin-dir`, p.ej. `~/.local/bin` sin permisos de administrador).
5. Si existe `logrotate`, genera `/etc/logrotate.d/sem-$USER` a partir de `deployment/logrotate.sem`.

El wrapper `mg` lee `cli.env` sin ejecutarlo como shell (solo claves `MG_WORKSPACE`, `MG_CONFIG`, `MG_IMAGE`, `MG_LOG_RETENTION_DAYS`, `MG_LOG_MAX_RUNS`). Las variables exportadas explicitamente tienen prioridad, por ejemplo `MG_IMAGE=sem:dev mg doctor`. Volver a ejecutar `./install.sh` es idempotente: reutiliza los valores guardados y no sobrescribe el `runtime.config.yaml` existente.

Estructura esperada:

```text
/opt/sem/users/<usuario>/          (o ~/.sem/workspace)
├── runtime.config.yaml
├── input/
│   ├── code/
│   ├── db/
│   └── documentation/
├── output/                        (incluye output/logs/)
└── state/
```

Prepara las entradas bajo `$MG_WORKSPACE/input/`, o impórtalas desde el dashboard. Git debe contener `code/` y `db/`; la documentación puede estar en `documentation/` de Git o aportarse por separado en `$MG_WORKSPACE/input/documentation/`. Ante documentos locales, Setup solicita conservarlos, reemplazarlos o cancelar.

En modo CLI, las entradas se preparan copiando las tres carpetas con esos nombres exactos:

```bash
cp -r /ruta/al/legado/code "$MG_WORKSPACE/input/code"
cp -r /ruta/al/legado/db "$MG_WORKSPACE/input/db"
cp -r /ruta/al/legado/documentation "$MG_WORKSPACE/input/documentation"
```

La documentación de módulos debe existir bajo `$MG_WORKSPACE/input/documentation`; si está vacío, `mg modules` no listará nada.

Para una prueba puntual contra otro workspace (por ejemplo el repo local) sin tocar la config guardada:

```bash
MG_WORKSPACE=$PWD MG_CONFIG=$PWD/orchestration/runtime.config.yaml mg modules
```

## Diagnostico De Servidor

Antes de arrancar migraciones por SSH, valida el entorno:

```bash
mg doctor
```

`mg doctor` comprueba Docker, daemon, imagen, herramientas dentro de la imagen, workspace, rutas `/app/...`, credenciales de GitHub Copilot y logrotate.

## Rotacion De Logs

`deployment/logrotate.sem` es la politica unica. La imagen la incluye en `/app/logrotate.sem` (usada por `mg logs --rotate`) y el instalador genera una copia por usuario en `/etc/logrotate.d/sem-$USER`, sustituyendo `/app/output` por el workspace del usuario. Comprime y rota:

```text
<workspace>/output/logs/runs/*/*.log
<workspace>/output/logs/runs/*/*.jsonl
<workspace>/output/logs/modules/*/*.log  (y un nivel mas)
```

Ademas, el wrapper aplica retencion interna de directorios de runs antes de ejecutar contenedores. Defaults:

```bash
MG_LOG_RETENTION_DAYS=30
MG_LOG_MAX_RUNS=200
```

Usa `MG_LOG_RETENTION_DAYS=-1` para desactivar purga por edad y `MG_LOG_MAX_RUNS=0` para desactivar limite por numero de runs.

## Dashboard

El dashboard es una SPA servida directamente por la API FastAPI (`api/dashboard_api.py`). Se arranca junto con la API al ejecutar el contenedor; no requiere un proceso separado.

Cuando el contenedor esta corriendo, el dashboard es accesible en:

```text
http://localhost:8080
```

La API key se inyecta automaticamente en el HTML al servir la pagina. Todos los endpoints `/api/*` requieren el header `X-API-Key`.

Opciones de arranque del servidor API (siempre vía Docker):

```bash
scripts/docker_rebuild.sh
# o:
docker compose -f deployment/docker-compose.yml up -d --build mg
```

`SEM_IN_CONTAINER=1` es un marcador interno que establece el propio contenedor (bind `0.0.0.0` automático); no debe definirse a mano en el host.

El dashboard refresca el estado via `/api/overview` por polling configurable y usa SSE (`/api/logs/stream`) para el log en tiempo real. Permite lanzar `mg start`, `mg stop` y sincronizar CodeGraph desde la propia interfaz.

Ver la tabla completa de endpoints en el `README.md` principal.

## Comandos De Uso

Ver configuracion efectiva:

```bash
mg config
```

Editar configuracion externa con el editor del usuario:

```bash
export EDITOR=vim
mg config edit
```

Listar modulos y submodulos:

```bash
mg modules
mg ps modules
mg modules --json
```

Sincronizar CodeGraph dentro del contenedor:

```bash
mg codegraph sync
```

Consultar estado:

```bash
mg state
mg state --run-id <run-id>
```

Arrancar o reanudar migracion:

```bash
mg start
```

Si no hay estado previo, empieza desde el primer modulo/submodulo migrable. Si existe estado `running`, `failed`, `stopped` o `stale`, reanuda el modulo/submodulo guardado.

Ejecutar modulo o submodulo concreto:

```bash
mg start --module "Nombre modulo"
mg start --module "Nombre modulo" --submodule "Nombre submodulo"
mg start -md "Codigo o nombre modulo" -sd "Codigo o nombre submodulo"
```

Ejecutar un solo submodulo sin avanzar automaticamente al siguiente:

```bash
mg start --no-auto-continue
```

Consultar logs:

```bash
mg logs --tail 200
mg logs --run-id <run-id>
mg logs --live        # log en tiempo real desde output/logs/
mg logs --rotate      # fuerza rotacion interna de runs y sale
```

Detener una ejecucion Docker activa del workspace:

```bash
mg stop
mg stop --run-id <run-id>
```

`mg stop` se ejecuta siempre desde el host, para poder hacer `docker stop` sobre el contenedor temporal etiquetado de ese usuario/workspace.

Consultar consumo y coste de tokens:

```bash
mg spend
mg spend --json
```

Lee `output/generated/.migration-state/token-usage-events.jsonl` y `token-usage.json`. Si faltan, los reconstruye desde `output/logs/runs/*/launcher.log`.

Listar submodulos abortados (alcanzaron el limite de reintentos de fix):

```bash
mg aborts
mg aborts --json
mg aborts --reopenable    # solo los que aun necesitan revalidacion
```

Reabrir un abort para nueva ejecucion:

```bash
mg reopen-abort --module "Nombre" --submodule "Sub"
mg reopen-abort --module "Nombre" --submodule "Sub" --scope qa
mg reopen-abort --module "Nombre" --submodule "Sub" --scope implement
mg reopen-abort --module "Nombre" --submodule "Sub" --scope all
mg reopen-abort --all     # reabre todos los aborts del workspace
```

Diagnostico del servidor (valida Docker, imagen, workspace, runtime y GitHub Copilot):

```bash
mg doctor
```

## Limpieza del workspace

La limpieza se hace exclusivamente desde `mg` y se rechaza mientras haya una
migración activa. `mg clean` usa `--generated-only` por defecto; los modos
`--output-only` y `--full` también están disponibles. Cada modo admite
`--dry-run`.

```bash
mg clean
mg clean --generated-only --dry-run
mg clean --output-only
mg clean --output-only --dry-run
mg clean --full
mg clean --full --dry-run
```

El dashboard no ofrece endpoint ni control para limpiar. Si la limpieza se
ejecuta desde la CLI, el dashboard detecta el cambio al refrescar el estado.

Para operaciones puntuales de Compose, usa el fichero del producto:

```bash
docker compose -f deployment/docker-compose.yml run --rm mg config
docker compose -f deployment/docker-compose.yml ps
```

## Multiusuario

El aislamiento se basa en usuario Linux, workspace propio y contenedores temporales. Cada usuario debe usar valores distintos para `MG_WORKSPACE` y `MG_CONFIG`.

La ejecucion queda auditada en:

```text
state/current.json
state/runs/<run-id>/status.json
output/logs/runs/<run-id>/live.log
output/logs/runs/<run-id>/launcher.log
output/logs/runs/<run-id>/events.jsonl
output/logs/runs/<run-id>/summary.md
```

Dentro de un mismo workspace, `mg start` crea `state/locks/workspace.lock` para evitar ejecuciones incompatibles. Dos usuarios pueden ejecutar en paralelo si usan workspaces separados.

## Credenciales

No se guardan credenciales en la imagen ni en git. El token de GitHub Copilot se carga desde el archivo de entorno privado o desde el entorno del proceso.

## Estado Actual

Implementado en esta fase:

- CLI `mg` headless.
- Dockerfile con CodeGraph y GitHub Copilot CLI instalados via `pnpm`.
- Docker Compose centralizado en `deployment/`.
- Configuracion runtime externa con `SEM_RUNTIME_CONFIG`.
- Comandos simples `mg ...` siempre vía Docker desde host.
- `mg doctor` para diagnostico de servidor.
- Instalador `install.sh` para workspace por usuario, config CLI persistente (`~/.config/sem/cli.env`) y logrotate.
- Listado de modulos/submodulos.
- `start` con reanudacion desde estado o primer pendiente.
- Logs, estado, auditoria basica por `run_id`.
- Lock por workspace.
- `mg stop` desde host para parar el contenedor del workspace.
- `mg codegraph sync` sincroniza los índices independientes de legacy y destino.
- API FastAPI (`api/dashboard_api.py`) con 27 endpoints JSON/SSE autenticados.
- Dashboard SPA (`dashboard/index.html`) servido por la propia API en `/`.
- Dos servidores MCP CodeGraph activos en el contenedor vía `.mcp.json`: `codegraph_legacy` y `codegraph_target`.

Pendiente o parcial:

- Validacion real con dos usuarios Linux distintos en el mismo servidor.
- Deteccion avanzada de locks obsoletos en `mg state`.
- Permisos read-only forzados sobre `input/**`.
- Notificaciones de fallo o finalizacion.
