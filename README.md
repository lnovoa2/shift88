# shift88

shift88 es una herramienta para dirigir migraciones incrementales de aplicaciones legacy hacia un proyecto destino configurable. No es la aplicacion migrada: es la CLI, el dashboard, la orquestacion, las reglas y los scripts que leen evidencias de entrada y generan artefactos de migracion.

## Que Hace

shift88 trabaja por modulos y submodulos:

```text
scoped CodeGraph sync (legacy + target)
  -> analyst
  -> backend / frontend
  -> validator
  -> fix / validator loop
  -> cierre del submodulo
```

El flujo genera task packs, codigo destino, reportes de validacion, defectos y estado de reanudacion bajo `output/generated/`.

## Decisiones De Diseno

- **Acelerador de migracion.** shift88 automatiza la mayor parte del analisis, la generacion y la validacion de cada submodulo, pero no garantiza una migracion completa al 100 %: se ha probado con un conjunto acotado de repositorios y cada migracion tiene escenarios propios, por lo que el resultado se revisa y completa con criterio humano.
- **Metodologia propia inspirada en SDD.** No aplica tal cual una metodologia de desarrollo guiado por especificaciones como OpenSpec: parte de esa idea (especificacion primero, codigo despues) y la personaliza para el flujo y los requisitos del autor. La documentacion se valida e indexa, el analyst genera un task pack por submodulo y el resto de agentes implementan y validan contra el.
- **Skills independientes del proveedor de IA.** La gestion de skills se resuelve en el propio motor de orquestacion; el agente `analyst` decide que skills aplican a cada submodulo y las asigna al resto de agentes.
- **Ejecucion secuencial.** Aunque el proceso admite varios agentes en paralelo, los submodulos se migran de uno en uno para evitar conflictos entre cambios simultaneos; la paralelizacion se reserva para cuando el tiempo lo requiera.
- **Control del ritmo.** Entre submodulos se puede continuar, parar o pedir confirmacion; la migracion se pausa y reanuda sin perder lo hecho.
- **Un proyecto a la vez**, con bloqueo de workspace que evita ejecuciones simultaneas.
- **Avance en Git.** Cada submodulo terminado es un commit en el repositorio destino.
- **Stacks como datos.** Cada stack destino se describe con un manifest y skills en YAML; se amplia sin tocar el motor.

## Entradas Y Salidas

Entradas dinámicas, tratadas como evidencia de solo lectura por defecto (se pueden importar desde el dashboard o preparar manualmente — ver sección «Flujo Para Un Proyecto Nuevo»):

```text
input/code/             codigo legacy
input/db/               DDL/scripts/base de datos legacy
input/documentation/    documentacion funcional/tecnica por modulo
```

Artefactos generados:

```text
output/generated/
  specs/<module>/<submodule>/submodule-task-pack.md
  reports/<module>/<submodule>/validation-report.md
  reports/<module>/<submodule>/defect-report.md
  reports/<module>/<submodule>/blocked-report.md
  .migration-state/<module>/<submodule>/<agent>.done
```

Los artefactos de codigo generado (`backend/`, `frontend/`) se publican en Git. El resto de artefactos (specs, reports, data-libraries, integration-clients, reimplemented-libs, logs) quedan bajo `output/` y se consultan desde el dashboard (Logs e History).

Artefactos previos o cache de preparacion:

```text
pre-migration/
```

## Repositorio De Ejemplo (.NET)

Hay un repositorio .NET (ASP.NET Web Forms), opcional y publico, en el mismo GitHub para probar shift88:

```text
https://github.com/lnovoa2/credit-desk.git
git@github.com:lnovoa2/credit-desk.git   # SSH, requiere clave
```

Al ser publico basta la URL HTTPS, sin clave SSH. Se puede clonar desde el dashboard (paso de origen del asistente) o con `git clone`, y usarlo como entrada en `input/code/`.

## Flujo De Migracion

Cada submodulo recorre tres fases. La cola se ordena topologicamente con CodeGraph y se procesa de uno en uno.

```text
PREPARE (analyst)  ->  IMPLEMENT (backend -> frontend)  ->  QA / FIX LOOP (validator <-> fix)
```

- **Pre-migracion del stack.** Las tareas `pre_migration` del manifest del stack activo se planifican al validar la documentacion y aparecen como el modulo `00-Stack-pre-migration`, siempre en primera posicion. Los stacks Java generan aqui las librerias de datos por esquema (`input/libs/<schema>-data`) a partir del DDL de `input/db`; sin DDL no se planifica nada.
- **PREPARE.** Sincroniza CodeGraph (legacy y destino) y ejecuta el `analyst`. Si el Coherence Gate lo bloquea se escribe `migration-abort.md`; si no, se escribe `submodule-task-pack.md`.
- **IMPLEMENT.** `backend` y despues `frontend`, siempre secuenciales. Si no hay alcance, escriben `backend-noop-report.md` o `frontend-noop-report.md` y continuan. Un fallo del backend aborta el submodulo.
- **QA / FIX LOOP.** El `validator` escribe `validation-report.md`, `defect-report.md` o `blocked-report.md`. Si hay defectos, `fix` corrige y se revalida hasta `max_iterations`; al agotarlo se escribe `migration-abort.md`.

### Estados de un submodulo

| Estado | Condicion | Accion del motor |
|---|---|---|
| `PENDING` | Sin `qa-fix-loop.done` ni abort activo | Se ejecuta en orden |
| `IN_PROGRESS` | Algun agente tiene `.done`, pero no `qa-fix-loop.done` | Continua desde el ultimo agente completado |
| `COMPLETE` | Tiene `qa-fix-loop.done` | Se salta |
| `DEFERRED` | Tiene `migration-abort.md` activo | Pasa al final de la cola |
| `BLOCKED_BY_DEPENDENCY` | `blocked-report.md` con ese motivo | Se reabre solo cuando termina el submodulo bloqueante |

Orden de ejecucion: primero los `IN_PROGRESS` (reanudacion), despues los `PENDING` por orden de modulo y al final los `DEFERRED`.

### Dependencias bloqueadas

Si un submodulo necesita artefactos que aun no ha generado otro, el `validator` emite `BLOCKED_BY_DEPENDENCY` e indica el submodulo bloqueante en `blocked-report.md`. El submodulo se difiere. Cuando el bloqueante completa (existe su `qa-fix-loop.done`), el motor borra el abort y lo devuelve a la cola. Tambien se comprueba al arrancar el motor, para resolver bloqueos de sesiones anteriores sin intervencion manual.

### Como leer un directorio de estado

`output/generated/.migration-state/<module>/<submodule>/`:

- Solo `analyst.done`: analizado, aun sin implementar.
- `backend.done` y `frontend.done`, sin `qa-fix-loop.done`: implementado, pendiente de QA.
- `validator.done` y `fix.done` repetidos: ha habido varios ciclos de correccion.
- `qa-fix-loop.done`: submodulo terminado; no se vuelve a ejecutar.
- `migration-abort.md` en `reports/<module>/<submodule>/`: abortado o bloqueado; el motor lo difiere.

### Progreso

El progreso mide pasos de agente, no submodulos: `completed_steps / (submodulos x 6 agentes)`. Se muestra como `XX% · Y/Z` en el dashboard y se actualiza al iniciar el run y al completar cada submodulo. Los submodulos con noop de backend o frontend cuentan igualmente sus pasos.

### Reanudar, reabrir y limpiar

- `mg start` reanuda desde el primer submodulo pendiente: salta los `COMPLETE`, continua los `IN_PROGRESS` y desbloquea los que ya tengan su dependencia lista. No hace falta empezar de cero.
- `mg aborts` lista los submodulos abortados y `mg reopen-abort --module "M" --submodule "S" [--scope qa|implement|all]` los reabre. Es preferible a borrar ficheros de estado a mano.
- `mg clean` limpia la salida generada y se rechaza con una migracion activa (ver «Limpieza»).

### Preguntas frecuentes

- **¿Puedo pausar y reanudar?** Si. El estado persiste en `.migration-state/` y `mg start` continua donde se quedo.
- **¿Que pasa si un submodulo agota los intentos del QA loop?** Se escribe `migration-abort.md` y queda diferido, sin bloquear al resto. Despues se revisa y se reabre con `mg reopen-abort`.
- **¿Por que algunos submodulos aparecen bloqueados?** Dependen de clases o interfaces que genera otro submodulo aun no completado; se desbloquean solos cuando este termina.
- **¿El frontend siempre genera UI?** No. Sin alcance de UI escribe `frontend-noop-report.md` y avanza. La excepcion es `background_process_ui`, si esta habilitado en `project.config.json`.
- **¿Que hace con el SQL legacy?** Con `contains_legacy_sql: true` el agente `backend` recibe contexto adicional para llevar las consultas a la capa de persistencia del stack destino.
- **¿Para que sirve CodeGraph?** Indexa simbolos, llamadas y modulos. Los agentes lo consultan antes de implementar para saber que existe, que falta y que impacto tiene un cambio; con el indice desactualizado trabajan con informacion incompleta. Actualiza con `make codegraph-sync`.

La documentacion completa (funcional y tecnica) esta en [`docs/index.html`](docs/index.html).

## Create Skill / Stack Builder

La pagina **Create Skill** (`#/stack-builder`) solo pide **nombre y texto o un ZIP**.
Un unico boton genera o importa, valida y registra automaticamente; al terminar
permite descargar el paquete. La guia opcional y copiable pide un stack completo:
manifest, capabilities, definition, policies y checklists de los cinco roles,
con el catalogo real de common y los perfiles aprobados por el servidor.
Los paquetes completos se validan/importan; el texto y los ZIP de informacion
pasan por un assessment critico antes de generar.
Los caminos usan el mismo contrato estatico; no ejecutan comandos
del paquete ni certifican compilacion, tests o funcionamiento real.

La barrera de seguridad valida en memoria antes de guardar archivos o invocar
la IA: formatos de datos cerrados, limites, rutas/ZIP/YAML seguros y rechazo de
scripts, hooks, secretos e instrucciones peligrosas conocidas. Los validators
deben pertenecer a perfiles del servidor. La IA devuelve JSON sin herramientas
de shell, archivos o MCP. Referencia: OWASP Top 10:2025; no es una certificacion
ni una garantia de bloquear todas las vulnerabilidades.

El protocolo de suficiencia, composicion, reglas de publicacion y compatibilidad
con la orquestacion esta en
[`orchestration/stack-builder/protocol.md`](orchestration/stack-builder/protocol.md).
La referencia estructural esta en
[`package.template.yaml`](orchestration/stack-builder/package.template.yaml);
es una plantilla, no un stack publicable. Un stack del cliente debe incluir
workload, toolchain y checklists efectivos para los cinco roles. No basta con
nombrar un framework o aportar un YAML que parsea.

**Persistencia externa:** ambos Compose montan el catalogo en
`/app/orchestration/target-stacks` y la configuracion queda en
`/app/output/config/shift88.db`. Se pueden configurar `MG_STACKS_DIR` y
`MG_STACK_IMPORTS_DIR` como rutas del host. La importacion por directorio sigue
disponible para administracion mediante `/api/stack-builder/packages/directory`,
no como otro campo del formulario. Recibe una ruta **visible desde el servidor/pod**,
por ejemplo `/stack-imports/python-fastapi`, no la ruta del ordenador del navegador.
Las fuentes se montan de solo lectura.
En ejecucion local, la raiz de importacion por defecto es `./stack-imports`;
`SHIFT88_STACK_IMPORT_ROOTS` permite al administrador autorizar otras raices.

Se guarda una copia validada en el catalogo y se recuerda la ruta de origen.
Tras reiniciar, los paquetes se descubren de nuevo sin cambiar el core. Si falta
una copia importada desde directorio, solo se restaura si el origen conserva la
misma identidad y huella de contenido. Los cambios del origen no sobrescriben
stacks registrados; borrar un stack tambien olvida su restauracion automatica.

En Kubernetes deben montarse PVCs para el catalogo y `/app/output`, ademas del
volumen de fuentes si se quiere restaurar desde el directorio original. El
usuario del proceso (uid 1000 en la imagen) necesita escritura en catalogo y
configuracion. La UI no puede crear mounts/PVCs ni garantizar su persistencia:
es responsabilidad del despliegue.

`input/**` y `output/**` no forman parte de la documentacion de la herramienta.

## Paquetes De Estilo Frontend

Los estilos frontend son paquetes locales por cliente. El dashboard descubre
automaticamente cada subcarpeta no vacia de:

```text
orchestration/config/front-style/<cliente>/
```

El nombre del directorio `<cliente>` es el valor que aparece en el selector
`Style` de la UI. Por ejemplo, si existe
`orchestration/config/front-style/acme/`, la UI mostrara `acme`.

Dentro de cada carpeta de cliente pueden vivir los ficheros de estilo necesarios:
`style.yaml`, `style.yml`, `style.json`, `README.md`, `style*.md`, logos, fuentes,
scripts o documentacion auxiliar. shift88 lee primero los manifiestos compactos
y solo carga referencias mas grandes cuando la tarea lo requiere.

El repositorio versiona solo el directorio base mediante `.gitkeep`; el contenido
de `orchestration/config/front-style/*` esta ignorado por Git. Los paquetes son
material local o especifico de cliente y no se suben al repositorio. Si no existe
ninguna subcarpeta de cliente, el selector `Style` queda vacio/deshabilitado y no
se aplica estilo personalizado.

## Librerías de entrada

Las librerías legacy se consultan en `<legacy_code_root>/libs` (por defecto `input/code/libs`). Las librerías ya migradas que se proporcionan para reutilización se consultan en `input/libs`; esta ruta es opcional y de solo lectura. El analista contrasta coordenada, versión, API consumida y disponibilidad para el build con el catálogo de la policy del stack activo. Las librerías creadas durante la ejecución se escriben en `output/generated/reimplemented-libs/`. Se pueden cambiar las rutas de entrada con `SEM_LEGACY_LIBS_ROOT` y `SEM_MIGRATED_LIBS_ROOT` o con `paths.legacy_libraries` y `paths.migrated_libraries`.

## Anadir Un Nuevo Stack Destino

El sistema de stacks es extensible por convencion: no es necesario tocar ningun fichero Python para soportar un nuevo stack.

### Paso 1 — Crear el directorio del stack

```text
orchestration/target-stacks/<id-del-stack>/
  stack.manifest.yaml       # unico fichero obligatorio
  skills/                   # skills especificas del stack (opcionales al principio)
```

El `<id-del-stack>` debe ser un identificador tecnico sin espacios, por ejemplo `dotnet` o `python-django`. Este mismo valor se usa como clave en `project.config.json`.

### Paso 2 — Rellenar el manifest

Edita `orchestration/target-stacks/<id-del-stack>/stack.manifest.yaml` y rellena al menos estos campos:

```yaml
stack:
  id: <id-del-stack>          # debe coincidir con la clave en project.config.json
  name: Nombre Comercial      # lo que aparece en el selector del dashboard
  status: ACTIVE

language:
  id: <lenguaje>              # p.ej. csharp, python, kotlin

skills:
  common: inherit             # hereda las skills comunes de orchestration/common/
  specific:
    - orchestration/target-stacks/<id-del-stack>/skills/mi-politica.yaml

agent_directives:
  analyst:  |
    # instrucciones de seleccion de skills para el analyst
  backend:  |
    # reglas y comandos para el agente backend
  frontend: |
    # scope y convenciones del frontend
  validator: |
    # politicas de validacion para este stack
  fix: |
    # restricciones y reglas del agente fix
```

Los campos `agent_directives` se inyectan en los prompts de cada agente mediante los tokens `{{ target_stack_<agente>_directives }}`. Si un agente no aplica al stack, deja el campo con un comentario descriptivo.

### Paso 3 — Registrar en project.config.json

Anade el nuevo stack al bloque `target_stack.supported_stacks`:

```json
"target_stack": {
  "default": "java_react",
  "active": "<id-del-stack>",
  "supported_stacks": {
    "<id-del-stack>": {
      "manifest": "orchestration/target-stacks/<id-del-stack>/stack.manifest.yaml"
    }
  }
}
```

El campo `manifest` es opcional si el directorio sigue la convencion `orchestration/target-stacks/<id>/stack.manifest.yaml`; en ese caso el registry lo resuelve automaticamente sin necesidad de declararlo.

### Paso 4 — Verificar

```bash
python3 -m pytest tests/test_target_stack_registry.py -v
make check-fast
```

Consulta los stacks disponibles y confirma el nuevo stack desde el dashboard o la configuración del proyecto.

### Que hereda el nuevo stack automaticamente

Al declarar `common: inherit` en el manifest, el stack recibe sin coste adicional las siguientes skills de `orchestration/common/common.manifest.yaml`:

- Gobernanza del codigo fuente original y DDL
- Politica de materializacion del proyecto y contexto de task pack
- Analisis de pantallas y fidelidad de layout
- Politica de tests basada en riesgo y ejecucion de verificacion

Si el stack no necesita alguna de esas skills, puede declarar `common: none` y listar manualmente las que quiera usar en `skills.specific`.

### Un proyecto a la vez (API)

La configuración describe un único proyecto. Si al iniciar una migración (`POST /api/start`) o un análisis (`POST /api/analysis/start`) quedan datos de otro proyecto, la API responde `409` con `{"code": "project_exists", "existing": {...}}` y el dashboard pide confirmación ("Existing project data will be deleted").

- `GET /api/project/existing`: propietario (`slug`, `name`), qué se borraría (`items`), `conflict` y `running`.
- `POST /api/project/reset` `{"confirm": true, "slug": "<slug existente>", "keep_config": false}`: borra salida de migración (clean), `output/analysis` y, salvo `keep_config`, la configuración del proyecto. Nunca borra stacks (`orchestration/target-stacks`, `output/stack-builder`), modelos/runners/proveedores ni credenciales. Se rechaza (409) con una migración o análisis en curso.

El dashboard solo habla con la API HTTP. Los endpoints se mantienen **por herramienta** (`/api/start|stop`, `/api/analysis/*`, `/api/stack-builder/*`): comparten poco comportamiento real (estado, pasos y limpieza difieren) y así cada herramienta queda claramente identificada sin una capa de parametrización. Solo la migración tiene CLI (`mg`).

### Stack Builder (dashboard `#/stack-builder`)

Entrada simplificada: nombre, texto libre o un ZIP arrastrado, guia opcional y una sola accion. Sin validacion manual ni campos de configuracion adicionales. El proceso es:

1. **Seguridad y suficiencia**: gate en memoria y assessment critico sin herramientas. Si falta informacion se indican preguntas; no se inventan decisiones ni se aceptan comandos arbitrarios.
2. **Generacion JSON**: agente (`orchestration/agents/stack-builder.md`, receta `orchestration/recipes/stack-builder.yaml`) con el proveedor/modelo del agente `analyst`, sin acceso a herramientas de archivos, shell o MCP. El servidor valida la respuesta antes de escribir en staging.
3. **Validacion** (`scripts/stack_builder.py`): manifest, referencias, duplicados con el core, contradicciones con el core, agentes, validadores, `common: inherit`, placeholders, etc.
4. **Registro atomico**: solo si es valido se mueve a `orchestration/target-stacks/`. El catalogo se descubre en cada llamada, asi que aparece en los selectores sin cambios de codigo ni reinicio.

API principal: `POST /api/stack-builder/intake/check|build`. Se mantienen `GET /api/stack-builder/schema|status|runs`, `POST /api/stack-builder/check|build|stop` y los endpoints de paquetes, tambien sujetos al gate.

## Analisis de codigo (dashboard `#/analysis`)

Convierte los prompts V2 de `pre-migration/legacy-doc-prep` en un flujo de producto: modulos → submodulos → especificacion → dependencias, cada step con un unico agente (`analyst`, mismo proveedor/modelo). Es reanudable y se genera en `output/analysis/`; "Publish" copia la documentacion a `input/documentation` para continuar con la validacion normal.

En el paso *Validate documentation* de la migracion: con documentacion se mantiene el comportamiento actual; sin documentacion pero con codigo aparece **Comenzar análisis**; sin ninguna de las dos se muestra el estado y no se puede iniciar. API: `GET /api/analysis/status`, `POST /api/analysis/start|stop|publish`.

Logs: `GET /api/logs?kind=migration|analysis|stack-builder` (y `/api/logs/stream?kind=`); el panel *Technical log* tiene un selector de tipo.

## Ejecutar Linux/Mac

CLI:

```bash
mg modules
mg start --module <modulo> --submodule <submodulo>
```

API + dashboard (solo vía Docker):

```bash
scripts/docker_rebuild.sh
# o:
docker compose -f deployment/docker-compose.yml up -d --build mg
```

El dashboard queda disponible en `http://localhost:8080`. La API key generada se muestra en los logs de inicio.

Lógica de negocio (selección automática): si el documento del submódulo trae lógica de negocio sustantiva, el analista usa la documentación como fuente; si no la trae, extrae la lógica del legacy (grafo legacy obligatorio). El grafo target siempre es obligatorio. No hay modos ni elección manual.


Diseño del dashboard: usa el sistema «Futuro Perfecto» (solo tema oscuro, tema por era 1998 → 2026 vía `data-era` en `<body>`), alojado en `dashboard/src/design-system/` (tokens, componentes, logos; ver su `README.md` y `preview.html`). `dashboard/src/dashboard.css` solo contiene layout del dashboard y debe usar únicamente tokens `var(--…)`: sin colores literales ni estilos de marca propios (lo verifica `tests/test_dashboard_design_system.py`). Tras cambiar el diseño, ejecuta `scripts/docker_rebuild.sh` (recompila el frontend en la imagen) y los tests.

Modo cloud/headless por Docker:

```bash
mg doctor
mg config
mg modules
mg start
mg state
```

En servidores Linux multiusuario se recomienda preparar cada usuario con:

```bash
./install.sh --build-image
mg doctor
```

La guia completa del modo CLI/cloud esta en `deployment/README_CLI.md`.

## Autenticacion — Dashboard Y CLI

shift88 soporta dos modos de acceso, configurables en `.env`:

### Modo sin autenticacion (por defecto, `MG_AUTH_ENABLED=0`)

El dashboard y la API se protegen con una API key estatica compartida que se canjea por un JWT (`POST /api/auth/service-token`); todas las llamadas a `/api/*` usan despues `Authorization: Bearer <JWT>`.
La clave se define en `MG_DASHBOARD_API_KEY`; si no se define, se genera una aleatoria en cada arranque.

El dashboard inyecta la clave automaticamente en el HTML al servirse y obtiene el JWT por si mismo, por lo que el navegador no necesita introducirla manualmente.

Desde CLI no se requiere `mg login`. Todos los comandos funcionan directamente.

### Modo con autenticacion OTP (produccion, `MG_AUTH_ENABLED=1`)

Cuando `MG_AUTH_ENABLED=1`, el dashboard muestra una pantalla de inicio de sesion. El flujo es:

1. El usuario introduce su email (debe estar en `MG_ALLOWED_EMAILS`).
2. El servidor envia un codigo OTP de 6 digitos por email (proveedor configurable: Resend, SendGrid o SMTP).
3. El usuario introduce el codigo en el dashboard o en el CLI.
4. El servidor emite un JWT firmado con `MG_JWT_SECRET` con duracion de 2 horas.

La sesion JWT se renueva automaticamente en el dashboard. Cuando expira, el usuario vuelve a la pantalla de login.

**Variables de entorno requeridas para este modo:**

```bash
MG_AUTH_ENABLED=1
MG_ALLOWED_EMAILS=["admin@tuempresa.com","otro@tuempresa.com"]
MG_JWT_SECRET=<256-bit-aleatorio>   # python3 -c "import secrets; print(secrets.token_hex(32))" — sin el, warning y sesiones invalidadas en cada reinicio
MG_ALLOWED_ORIGINS=https://sem.tuempresa.com   # CORS; obligatorio definirlo en contenedor si hay clientes cross-origin
MG_EMAIL_PROVIDER=resend            # o sendgrid, smtp
MG_EMAIL_API_KEY=<api-key-del-proveedor>
MG_EMAIL_FROM=sem@tuempresa.com
```

### CLI — Login y logout

Los comandos `mg login` y `mg logout` gestionan la sesion CLI cuando `MG_AUTH_ENABLED=1`.
El token se almacena en `~/.mg/auth.json` (modo 600, solo lectura del usuario).

```bash
# Iniciar sesion (solicita email y codigo OTP por terminal)
mg login

# Cerrar sesion (borra el token local)
mg logout
```

El CLI apunta al dashboard en `MG_DASHBOARD_URL` (por defecto `http://localhost:8080`).
Tras `mg logout`, cualquier otro comando `mg` devuelve error hasta que se vuelva a ejecutar `mg login`.

> `mg login` y `mg logout` siempre estan disponibles sin autenticacion previa —
> son los comandos de arranque y cierre del flujo de auth, no pueden requerirlo.

### Probar el envio de email en desarrollo

Hay tres opciones para probar el flujo OTP sin configurar un proveedor real:

#### Opcion 1 — Provider `console` (mas simple)

Imprime el codigo OTP directamente en los logs del servidor. No requiere ningun servicio externo.

```bash
# .env.local
MG_AUTH_ENABLED=1
MG_ALLOWED_EMAILS=["tu@email.com"]
MG_JWT_SECRET=<secreto>
MG_EMAIL_PROVIDER=console   # imprime el codigo en stdout del contenedor
```

El codigo aparece en los logs al hacer login:

```
======================================================
  [mg-auth] OTP CODE for tu@email.com
  Code     : 481932
  Expires  : 15 min
======================================================
```

Ver los logs en tiempo real con el contenedor activo:

```bash
docker compose -f deployment/docker-compose.yml logs -f mg
# o
mg logs --live
```

#### Opcion 2 — Mailpit (SMTP local con UI)

Mailpit es un servidor SMTP de desarrollo que captura todos los emails salientes y los muestra en una interfaz web. No envia nada a internet.

```bash
# Levantar Mailpit (web en :8025, SMTP en :1025)
docker run -d --name mailpit \
  -p 1025:1025 -p 8025:8025 \
  axllent/mailpit
```

Configuracion en `.env.local`:

```bash
MG_EMAIL_PROVIDER=smtp
MG_EMAIL_FROM=sem@localhost
MG_SMTP_HOST=host.docker.internal   # desde dentro del contenedor hacia el host
MG_SMTP_PORT=1025
MG_SMTP_TLS=0
```

Abre `http://localhost:8025` para ver los emails recibidos con el codigo OTP.

#### Opcion 3 — SendGrid con cuenta gratuita

SendGrid ofrece 100 emails/dia gratis en el plan Free. Para desarrollo es suficiente con una cuenta real; no hay modo sandbox separado en la API v3.

```bash
MG_EMAIL_PROVIDER=sendgrid
MG_EMAIL_API_KEY=SG.<tu-api-key>
MG_EMAIL_FROM=verified-sender@tudominio.com   # debe estar verificado en SendGrid
```

El `from` debe ser un sender verificado en tu cuenta SendGrid (single sender verification o domain authentication).

### Resumen por modo

| Situacion | Dashboard | CLI `mg` |
|-----------|-----------|---------|
| `MG_AUTH_ENABLED=0` | API key inyectada en HTML | Sin restriccion |
| `MG_AUTH_ENABLED=1`, sin sesion | Pantalla de login OTP | `mg login` primero |
| `MG_AUTH_ENABLED=1`, sesion activa | Acceso completo (JWT 2h) | Todos los comandos disponibles |
| `MG_AUTH_ENABLED=1`, sesion expirada | Redirige a login | `mg login` de nuevo |

## Docker — Imagen Con API, Dashboard Y MCP CodeGraph

| Recurso | Ruta |
|---|---|
| Codigo fuente | `https://github.com/lnovoa2/shift88` |
| Imagen (GHCR) | `ghcr.io/lnovoa2/shift88:latest` (o `:sha-<commit>`), publicada por el pipeline en cada push a `main` |
| Repo de ejemplo (publico, opcional) | `https://github.com/lnovoa2/credit-desk` |

Si el paquete de GHCR es privado, el propietario debe dar acceso de lectura a cada usuario (GitHub → Packages → `shift88` → Package settings → Manage access) y el usuario ejecuta `echo <TOKEN> | docker login ghcr.io -u <usuario> --password-stdin` con un token con permiso `read:packages`.

Este modo arranca la API FastAPI, el dashboard web y el servidor MCP de CodeGraph dentro de un unico contenedor. No requiere UI grafica ni Python local.

### Requisitos previos

- Docker 24+ instalado y daemon activo.
- Clave SSH disponible en `~/.ssh` para clonar repositorios privados (opcional).

### 1. Preparar configuracion

Copia la plantilla de variables de entorno:

```bash
cp .env.example .env.local
# edita .env.local con tus credenciales reales
```

Edita `.env` y rellena al menos:

```bash
MG_DASHBOARD_API_KEY=<clave-aleatoria-fuerte>   # requerida en produccion
MG_DASHBOARD_PORT=8080                           # puerto del host
MG_CONFIG=/ruta/a/runtime.config.yaml           # opcional; si se omite usa el runtime del repo
COPILOT_GITHUB_TOKEN=<tu-token>                  # o conecta Copilot desde la pantalla Agents
MG_SWAGGER=1                                     # opcional: activa /docs y /redoc en desarrollo
```

Si `MG_DASHBOARD_API_KEY` no se define, la API genera una clave aleatoria en cada arranque y la muestra en los logs de inicio.

#### Runner GitHub Copilot

GitHub Copilot es el unico runner y proveedor: los agentes se ejecutan con los modelos de **tu** licencia. Cada agente elige su modelo en el dashboard (pantalla Agents) y la credencial es `COPILOT_GITHUB_TOKEN` (o la conexion desde el dashboard). Los modelos de Copilot se descubren automaticamente de la cuenta al arrancar (cache de 6 h, por cuenta) y no hay que listarlos a mano.

1. Crea un fine-grained personal access token en <https://github.com/settings/personal-access-tokens/new> con el permiso de cuenta **Copilot Requests**.
2. Anadelo a `.env.local`:

```bash
COPILOT_GITHUB_TOKEN=<tu-token>
```

3. Levanta el contenedor (`scripts/docker_rebuild.sh` o `docker compose ... up -d --build mg`) y selecciona `copilot` como runner de un agente en el dashboard.

Si el descubrimiento falla (sin token valido o sin DNS en el contenedor), se usa una lista de respaldo; `SEM_COPILOT_DISCOVERY=0` lo desactiva.

#### Arranque rapido desde una imagen publicada (sin clonar el repo)

Con Compose, extrae los ficheros de arranque de la propia imagen, rellena `SEM_IMAGE`, `COPILOT_GITHUB_TOKEN` y `MG_DASHBOARD_API_KEY` en `.env.local` y levanta el servicio:

```bash
mkdir shift88 && cd shift88
docker pull ghcr.io/lnovoa2/shift88:latest
docker run --rm ghcr.io/lnovoa2/shift88:latest cat /app/deployment/docker-compose.user.yml > docker-compose.user.yml
docker run --rm ghcr.io/lnovoa2/shift88:latest cat /app/.env.example > .env.local
docker compose -f docker-compose.user.yml --env-file .env.local up -d
```

Compose crea `./data` y publica el dashboard solo en `127.0.0.1:8080`. Como alternativa, una sola orden `docker run`:

Con Docker instalado, usa la imagen publicada por el pipeline en `main` (`ghcr.io/lnovoa2/shift88:latest`, o `:sha-<commit>` para fijar una versión). Si el paquete en GHCR es privado, ejecuta antes `docker login <registry>`. El primer arranque descarga la imagen automaticamente:

```bash
docker run -d --name shift88 --restart unless-stopped --init \
  -p 127.0.0.1:8080:8080 \
  -v shift88-input:/app/input \
  -v shift88-output:/app/output \
  -v shift88-codegraph:/app/pre-migration/codegraph \
  -v shift88-stacks:/app/orchestration/target-stacks \
  -v shift88-home:/home/sem \
  -e HOME=/home/sem \
  -e MG_DASHBOARD_BIND=0.0.0.0 \
  ghcr.io/lnovoa2/shift88:latest \
  python /app/api/dashboard_api.py --allow-remote-bind
```

Abre <http://localhost:8080> y conecta GitHub Copilot desde la UI. Los datos y las skills de stacks quedan en volumenes persistentes de Docker; no se incluyen credenciales en la imagen. El puerto solo escucha en localhost: no publiques el dashboard en Internet sin habilitar autenticacion. Para clonar repositorios privados mediante SSH, monta tambien tus claves con `--mount type=bind,src="$HOME/.ssh",dst=/home/sem/.ssh-host,readonly` (si existe ese directorio). Para parar: `docker stop shift88`; para volver a arrancar: `docker start shift88`.

### 2. Construir la imagen

Desde la raiz del repo:

```bash
docker build -t sem:latest .
```

La imagen instala CodeGraph (`@colbymchenry/codegraph@0.9.7`) y GitHub Copilot CLI (`@github/copilot`) via `pnpm`, y expone el puerto `8080`.

Construir y arrancar el servicio soportado con Compose:

```bash
docker compose -f deployment/docker-compose.yml up -d --build mg
```

### 3. Arrancar el contenedor

Con Docker directamente (modo desarrollo, workspace en el repo local):

Linux/macOS:

```bash
docker run --rm -it \
  --env-file .env \
  -p 8080:8080 \
  -v "$PWD/input:/app/input:rw" \
  -v "$PWD/output:/app/output:rw" \
  -v "$PWD/pre-migration:/app/pre-migration:rw" \
  -v "$HOME/.ssh:/root/.ssh:ro" \
  sem:latest
```

Windows (PowerShell):

```powershell
docker run --rm -it `
  --env-file .env `
  -p 8080:8080 `
  -v "${PWD}/input:/app/input:rw" `
  -v "${PWD}/output:/app/output:rw" `
  -v "${PWD}/pre-migration:/app/pre-migration:rw" `
  -v "${env:USERPROFILE}/.ssh:/root/.ssh:ro" `
  sem:latest
```

Con Docker Compose (recomendado para produccion/servidor):

```bash
docker compose -f deployment/docker-compose.yml up -d --build mg
```

El Compose espera la variable `MG_CONFIG` apuntando al runtime YAML externo. Si no tienes uno, copia la plantilla:

```bash
cp deployment/runtime.cloud.example.yaml /ruta/a/runtime.config.yaml
export MG_CONFIG=/ruta/a/runtime.config.yaml
```

Para usar la CLI `mg` dentro del contenedor arrancado con Compose:

```bash
docker compose -f deployment/docker-compose.yml run --rm mg mg <comando>
```

`docker compose -f deployment/docker-compose.yml up -d --build mg` arranca el servidor API/dashboard. `docker compose -f deployment/docker-compose.yml run --rm mg mg <cmd>` ejecuta un comando CLI puntual sin levantar el servidor.

### 4. Verificar que la API esta arriba

```bash
curl http://localhost:8080/health
```

Respuesta esperada:

```json
{"status": "ok", "mode": "server"}
```

### 5. Acceder al dashboard

Abre en el navegador:

```text
http://localhost:8080          # dashboard principal
http://localhost:8080/docs     # Swagger UI (solo si MG_SWAGGER=1 en .env)
http://localhost:8080/redoc    # ReDoc (solo si MG_SWAGGER=1 en .env)
```

En Swagger, pulsa **Authorize** e introduce el valor de `MG_DASHBOARD_API_KEY` para autenticarte.

### 6. MCP CodeGraph dentro del contenedor

CodeGraph arranca como dos servidores MCP aislados cuando se ejecuta el runner `copilot`. La configuración vive en `.mcp.json` (incluido en la imagen):

```json
{
  "mcpServers": {
    "codegraph_legacy": {"command": "sh", "args": ["scripts/codegraph_mcp.sh", "legacy"]},
    "codegraph_target": {"command": "sh", "args": ["scripts/codegraph_mcp.sh", "target"]}
  }
}
```

El analista consulta `codegraph_legacy` para el código origen y `codegraph_target` para el código generado. El resto de agentes consulta el grafo destino. Las rutas se configuran con `SEM_LEGACY_CODE_ROOT`, `SEM_GENERATED_CODE_ROOT`, `SEM_LEGACY_GRAPH_ROOT` y `SEM_TARGET_GRAPH_ROOT` (o el padre `SEM_CODEGRAPH_ROOT`). En Docker, `MG_LEGACY_CODE_HOST`, `MG_GENERATED_CODE_HOST`, `MG_LEGACY_GRAPH_HOST` y `MG_TARGET_GRAPH_HOST` fijan las rutas del host; las correspondientes `MG_*_CONTAINER_PATH` fijan rutas absolutas del contenedor. Por defecto se conserva `input/code`; se puede apuntar a `input/legacy`.

Para sincronizar el indice manualmente desde el host:

```bash
curl -X POST http://localhost:8080/api/codegraph-sync \
  -H "X-API-Key: <tu-api-key>"
```

### 7. Detener el contenedor

```bash
docker compose -f deployment/docker-compose.yml down
```

o si se lanzo con `docker run`:

```bash
docker stop <container-id>
```

### Contenido de la imagen

La imagen (`python:3.12-slim`) incluye lo siguiente instalado:

| Componente | Version | Proposito |
|-----------|---------|----------|
| Python | 3.12 | Runtime de la API y scripts |
| CodeGraph | `@colbymchenry/codegraph@0.9.7` | Indexacion de codigo, servidor MCP |
| GitHub Copilot CLI | `@github/copilot@1.0.98` | Runner de agentes |
| Node.js | sistema | Requerido por pnpm/codegraph/copilot |
| git, openssh-client | sistema | Clonado de repos legacy |

El `CMD` por defecto lanza `python /app/api/dashboard_api.py`. Para usar la CLI en lugar del servidor:

```bash
docker run --rm sem:latest mg <comando>
```

## CLI mg — Comandos

`mg` es el wrapper CLI para operar shift88 en modo headless/cloud. Desde el host ejecuta siempre los comandos mediante Docker; dentro del contenedor (marcador interno `SEM_IN_CONTAINER=1`, que establece el propio contenedor) ejecuta directamente. El flag `--docker` es un no-op.

### Autenticacion CLI

Solo disponibles cuando `MG_AUTH_ENABLED=1`. El dashboard debe estar corriendo (`docker compose -f deployment/docker-compose.yml up -d --build mg`).

| Comando | Descripcion |
|---------|-------------|
| `mg login` | Inicia sesion interactiva: pide email y codigo OTP; guarda JWT en `~/.mg/auth.json` |
| `mg logout` | Cierra sesion y borra el token local; bloquea comandos hasta el siguiente `mg login` |

Configura la URL del dashboard con `MG_DASHBOARD_URL` (por defecto `http://localhost:8080`).

### Diagnostico y configuracion

| Comando | Descripcion |
|---------|-------------|
| `mg doctor` | Valida Docker, imagen, workspace, runtime config y logrotate |
| `mg config` | Muestra la configuracion efectiva del runtime |
| `mg config edit` | Abre el runtime YAML con `$EDITOR` / `$VISUAL` |

### Modulos

| Comando | Descripcion |
|---------|-------------|
| `mg modules` | Lista modulos y submodulos detectados en `input/documentation/` |
| `mg modules --json` | Igual, en formato JSON |
| `mg ps modules` | Alias de `mg modules` |

### Ejecucion

| Comando | Descripcion |
|---------|-------------|
| `mg start` | Arranca o reanuda desde el primer submodulo pendiente |
| `mg start --module "Nombre"` | Ejecuta un modulo concreto |
| `mg start --module "Nombre" --submodule "Sub"` | Ejecuta un submodulo concreto |
| `mg start -md "codigo" -sd "codigo"` | Igual usando codigo/alias corto |
| `mg start --no-auto-continue` | Ejecuta un solo submodulo y para; no avanza automaticamente |
| `mg stop` | Detiene el contenedor Docker activo del workspace |
| `mg stop --run-id <id>` | Detiene un run concreto por ID |

### Estado y logs

| Comando | Descripcion |
|---------|-------------|
| `mg state` | Muestra el estado actual del workspace |
| `mg state --run-id <id>` | Muestra el estado de un run concreto |
| `mg logs` | Ultimas 80 lineas del log del run activo |
| `mg logs --tail 200` | Ultimas N lineas del log |
| `mg logs --run-id <id>` | Log de un run concreto |
| `mg logs --live` | Log en tiempo real desde `output/logs/` |
| `mg logs --rotate` | Fuerza la rotacion interna de directorios de runs y sale |

### Submodulos abortados

| Comando | Descripcion |
|---------|-------------|
| `mg aborts` | Lista submodulos que alcanzaron el limite de reintentos de fix |
| `mg aborts --json` | Igual, en formato JSON |
| `mg aborts --reopenable` | Solo muestra aborts que aun necesitan revalidacion |
| `mg reopen-abort --module "M" --submodule "S"` | Reabre un abort para nueva ejecucion |
| `mg reopen-abort --module "M" --submodule "S" --scope qa` | Reabre solo la fase QA |
| `mg reopen-abort --module "M" --submodule "S" --scope implement` | Reabre fase de implementacion |
| `mg reopen-abort --module "M" --submodule "S" --scope all` | Reabre todas las fases |
| `mg reopen-abort --all` | Reabre todos los aborts del workspace |

### Consumo y coste

| Comando | Descripcion |
|---------|-------------|
| `mg spend` | Muestra resumen de tokens consumidos y coste estimado |
| `mg spend --json` | Igual, en formato JSON (usado por el dashboard) |

El comando lee `output/generated/.migration-state/token-usage-events.jsonl` y `token-usage.json`. Si faltan, los reconstruye desde `output/logs/runs/*/launcher.log`.

### CodeGraph

| Comando | Descripcion |
|---------|-------------|
| `mg codegraph sync` | Sincroniza el indice de CodeGraph dentro del contenedor |

### Variables de entorno del wrapper

| Variable | Default | Descripcion |
|----------|---------|-------------|
| `MG_WORKSPACE` | `/opt/sem/users/$USER` | Ruta al workspace del usuario |
| `MG_CONFIG` | `$MG_WORKSPACE/runtime.config.yaml` | Ruta al runtime YAML externo |
| `MG_IMAGE` | `sem:latest` | Imagen Docker a usar |
| `MG_DASHBOARD_PORT` | `8080` | Puerto del dashboard/API |
| `MG_DASHBOARD_API_KEY` | (generado) | API key del dashboard |
| `MG_LOG_RETENTION_DAYS` | `30` | Dias de retencion de logs de runs (`-1` = sin limite) |
| `MG_LOG_MAX_RUNS` | `200` | Numero maximo de directorios de runs (`0` = sin limite) |

## Servidor Linux Por SSH

Para operar shift88 en un servidor Linux compartido, instala el wrapper y prepara un workspace por usuario:

```bash
ssh usuario@servidor
cd /ruta/al/repo/sem
./install.sh --build-image
mg doctor
```

El instalador crea el workspace (`/opt/sem/users/<usuario>/` si existe `/opt/sem/users`; si no, `~/.sem/workspace`):

```text
<workspace>/
  runtime.config.yaml
  input/code
  input/db
  input/documentation
  output        (incluye output/logs)
  state
```

Persiste workspace, config e imagen (`sem:latest` por defecto) en `~/.config/sem/cli.env`, que el wrapper `mg` lee en cada invocacion (las variables `MG_*` exportadas tienen prioridad). Enlaza `mg` en `/usr/local/bin` (o `--bin-dir ~/.local/bin` sin permisos de administrador), genera `/etc/logrotate.d/sem-<usuario>` desde `deployment/logrotate.sem` si existe `logrotate`, y no publica la imagen en ningun registry. Si la imagen ya fue distribuida por otro medio, omite `--build-image`. Detalles en `deployment/README_CLI.md`.

Comandos diarios por SSH:

```bash
cd /opt/sem/users/$USER/input/code
mg doctor
mg modules
mg start
mg state
mg logs --tail 200
mg spend --json
```

`mg spend --json` es el punto unico para consultar consumo/coste desde CLI y dashboard. Lee `output/generated/.migration-state/token-usage-events.jsonl` y `token-usage.json`; si faltan, los reconstruye desde `output/logs/runs/*/launcher.log`.

La consola de `mg start` muestra solo warnings/errores. El log completo queda en:

```text
/opt/sem/users/<usuario>/output/logs/runs/<run-id>/launcher.log
```

La rotacion se aplica en dos capas: logrotate del sistema para comprimir/truncar logs y retencion interna de directorios de runs. Puedes ajustar la retencion interna con `MG_LOG_RETENTION_DAYS` y `MG_LOG_MAX_RUNS`.

Tests:

```bash
python3 -m pytest
```

Chequeo de preparacion local:

```bash
make check-fast
```

Chequeo completo, incluyendo tests:

```bash
make check
```

Instalacion de dependencias de desarrollo (solo para tests y `make check`):

```bash
python3 -m pip install -e ".[dev]"
```

## API REST — Endpoints

La API vive en `api/dashboard_api.py` y arranca en el puerto `8080` (configurable con `MG_DASHBOARD_PORT`). Todos los endpoints bajo `/api/*` (salvo el flujo de login) requieren `Authorization: Bearer <JWT>` en ambos modos:

- `MG_AUTH_ENABLED=0`: la API key (`MG_DASHBOARD_API_KEY`) se canjea **una vez** por un JWT con `POST /api/auth/service-token` (header `X-API-Key`). La API key nunca es credencial directa de otros endpoints.
- `MG_AUTH_ENABLED=1`: el JWT se obtiene con el flujo OTP por email; `service-token` devuelve 403.

La API key se genera aleatoriamente en cada arranque salvo que `MG_DASHBOARD_API_KEY` este definida en el entorno. En modo `AUTH=0` la clave se inyecta automaticamente en el HTML del dashboard.

La UI Swagger esta deshabilitada salvo `MG_SWAGGER=1` (`/docs`, `/redoc`, `/openapi.json`). Usa esta tabla como referencia.

### Seguridad de la API (OWASP)

| Control | Comportamiento |
|---------|----------------|
| Cabeceras de seguridad | Todas las respuestas (incluidos 401/404/422/429 y SSE) llevan `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` y `Referrer-Policy: strict-origin-when-cross-origin`. `Strict-Transport-Security` solo si la peticion llega por HTTPS (directo o `X-Forwarded-Proto: https` del ALB). `/docs` y `/redoc` quedan exentos de CSP |
| CORS | `MG_ALLOWED_ORIGINS` (lista separada por comas). Sin definir: `*` en local; en contenedor no se permite ningun origen cruzado y se avisa al arrancar (el dashboard es same-origin y no se ve afectado). Metodos `GET, POST`; headers `Authorization, Content-Type`; sin credenciales |
| JWT | Firmado HS256 con PyJWT. Sin `MG_JWT_SECRET` se usa un secreto aleatorio y se emite un warning: todas las sesiones se invalidan al reiniciar |
| Rate limiting | `POST /api/start` 10/min, `POST /api/codegraph-sync` 5/min, por usuario (claim `sub` del JWT; IP como respaldo). Exceso: `429` con `Retry-After` y `Cache-Control: no-store` |
| Validacion de bodies | Todos los `POST` con body se validan con modelos Pydantic: campos desconocidos, tipos invalidos o valores fuera de rango devuelven `422`. Los bodies deben enviarse con `Content-Type: application/json` |
| Anti-SSRF | `clone-git` y `branches` rechazan (`422`) URLs cuyo host sea `localhost` o una IP literal no publica (loopback, RFC 1918, link-local/metadata `169.254.x`, CGNAT, IPv6 locales, formas numericas como `127.1`). Los hostnames no se resuelven por DNS |
| Logs de auth | Cada `401` genera `WARNING sem.auth 401 path=... ip=... reason=...` (IP de `X-Forwarded-For` o del cliente). El token nunca se registra |

### Autenticacion

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| POST | `/api/auth/request-code` | No | Envia codigo OTP al email; body: `{"email": "..."}`. Devuelve 403 si el email no esta en `MG_ALLOWED_EMAILS`, 429 si esta en cooldown |
| POST | `/api/auth/verify-code` | No | Verifica OTP y emite JWT; body: `{"email": "...", "code": "123456", "session_hours": 2}`. Devuelve `{"token", "expires_at_epoch", "email"}` |
| POST | `/api/auth/service-token` | `X-API-Key` | Solo `AUTH=0`: canjea la API key por un JWT de 10 h. `403` si `AUTH=1` |
| GET | `/api/auth/me` | Si (JWT) | Devuelve `{"email", "token_expires_at"}` de la sesion activa |
| POST | `/api/auth/stream-token` | Si (JWT) | Emite un token de un solo uso valido 30 s para abrir el SSE: `{"token", "expires_in": 30}` |

### Endpoints de salud

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| GET | `/health` | No | Health check. Devuelve `{"status":"ok"}` o `503 shutting_down` |
| GET | `/healthz` | No | Alias de `/health` |
| GET | `/ready` | No | Readiness check — valida workspace y engine |
| GET | `/readyz` | No | Alias de `/ready` |

### Dashboard

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| GET | `/` | No | Sirve `dashboard/index.html` con API key inyectada |
| GET | `/dashboard` | No | Alias de `/` |

### Estado y monitorizacion

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| GET | `/api/state` | Si | Estado actual de la ejecucion con tiempo transcurrido y modo |
| GET | `/api/modules` | Si | Lista de modulos y submodulos |
| GET | `/api/logs` | Si | Ultimas N lineas de log; acepta `?tail=` (20–1000, defecto 160) |
| GET | `/api/artifacts` | Si | Lista de artefactos bajo `output/generated/`; acepta `?limit=` (defecto 120) |
| GET | `/api/doctor` | Si | Diagnostico de configuracion y entorno |
| GET | `/api/run-summary` | Si | Resumen terminal del run; acepta `?run_id=` |
| GET | `/api/overview` | Si | Estado + logs + consumo + modulos agregados (endpoint principal del dashboard) |
| GET | `/api/logs/stream` | Si (Bearer o `?token=`) | SSE — stream de log en tiempo real; keep-alive cada 1 s. Acepta `Authorization: Bearer <JWT>` o `?token=<stream token>` de `POST /api/auth/stream-token` (un solo uso, 30 s). El JWT de sesion **no** se acepta en la query |
| GET | `/api/aborts` | Si | Lista de submodulos abortados; acepta `?reopenable_only=true` |

### Configuracion

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| GET | `/api/config` | Si | Lee `project.config.json`, agentes activos y stacks disponibles |
| POST | `/api/config/target-stack` | Si | Cambia el stack destino activo; body: `{"value": "<stack_id>"}` |
| POST | `/api/config/frontend-style` | Si | Establece el paquete de estilo frontend; body: `{"value": "<perfil>"}` |
| POST | `/api/config/input-mode` | Si | Establece el modo de migracion; body: `{"value": "<estrategia>", "viability_level": "..."}` |
| GET | `/api/config/agent-models` | Si | Lee el modelo asignado a cada agente activo |
| POST | `/api/config/agent-models` | Si | Asigna modelos a agentes; body: `{"models": {"backend": "gpt-5", "frontend": "gpt-5-mini"}}` |

### Preflight

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| GET | `/api/preflight/status` | Si | Estado completo del workspace de preflight (inventario de docs, evidencia DB, contexto) |
| GET | `/api/preflight/op-status` | Si | Estado ligero de la operacion de preflight en curso (poll) |
| POST | `/api/preflight/run-intake` | Si | Lanza el pipeline de normalizacion de documentacion; body: `{"force": false}` |
| POST | `/api/preflight/clone-git` | Si | Importa `code` y `db` de Git. La documentacion puede aportarse en `input/documentation`; si ambas fuentes la contienen, exige `documentation_policy: "keep"` o `"replace"`. Body: `{"url", "branch", "documentation_policy"}`. Valida las entradas antes de copiarlas. `422` si la URL apunta a red privada/localhost |
| GET | `/api/preflight/branches` | Si | Lista ramas remotas; acepta `?url=<repo_url>`. `422` si la URL apunta a red privada/localhost |
| POST | `/api/preflight/save-context` | Si | Guarda el contexto de migracion; body: `{"project_name", "strategy", "viability_level"}` |

### Control de ejecucion

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| POST | `/api/start` | Si | Arranca o reanuda la migracion; body opcional: `{"use_selection": true, "module": "...", "submodule": "..."}`. Limite 10/min |
| POST | `/api/stop` | Si | Detiene la ejecucion activa |
| GET | `/api/start-target` | Si | Devuelve el proximo modulo/submodulo a ejecutar y si hay un run activo |
| POST | `/api/aborts/reopen` | Si | Reabre un abort; body: `{"module", "submodule", "scope": "qa|implement|all", "all_records": false}` |
| POST | `/api/codegraph-sync` | Si | Lanza sincronizacion de CodeGraph en segundo plano; bloqueado si hay un run activo. Limite 5/min |

### Progresion

| Metodo | Ruta | Auth | Descripcion |
|--------|------|------|-------------|
| GET | `/api/progression/status` | Si | Estado del gate de progresion tras completar un submodulo; acepta `?run_id=` |
| GET | `/api/progression/pending-path` | Si | Lista de submodulos que Auto ejecutaria a continuacion |
| POST | `/api/progression/decide` | Si | Decide la accion de progresion; body: `{"decision": "next|auto|ask|stop|select", "module": "...", "submodule": "..."}`. `422` si `decision` no es uno de esos valores |

### Ejemplo de llamada

```bash
API_KEY="tu-api-key"

# AUTH=0: canjear la API key por un JWT (con AUTH=1 el JWT sale de verify-code)
JWT=$(curl -s -X POST -H "X-API-Key: $API_KEY" http://localhost:8080/api/auth/service-token | jq -r .token)

# Estado actual
curl -H "Authorization: Bearer $JWT" http://localhost:8080/api/state

# Arrancar migracion
curl -X POST -H "Authorization: Bearer $JWT" \
  -H "Content-Type: application/json" \
  -d '{"use_selection": false}' \
  http://localhost:8080/api/start

# Log en tiempo real (SSE) con Bearer...
curl -N -H "Authorization: Bearer $JWT" http://localhost:8080/api/logs/stream
# ...o con un stream token de un solo uso (lo que usa EventSource en el navegador)
ST=$(curl -s -X POST -H "Authorization: Bearer $JWT" http://localhost:8080/api/auth/stream-token | jq -r .token)
curl -N "http://localhost:8080/api/logs/stream?token=$ST"

```

La limpieza se gestiona desde la CLI con `mg clean`; el dashboard no expone una acción de limpieza. Si los archivos se limpian externamente, el dashboard detecta el cambio al actualizar su estado.

## Requisitos

La ejecucion es siempre vía Docker. En el host hace falta Docker (o Colima en macOS), `make` y el wrapper `mg` (`./install.sh`). `copilot`, `codegraph` y las demas herramientas viven dentro de la imagen.

## Resumen De Uso Y Configuracion

Este es el flujo recomendado para una persona que quiere usar la herramienta.

1. Instalar el wrapper `mg` del host (la primera vez):

```bash
./install.sh
```

2. Crear la configuracion. Copia el ejemplo:

```bash
cp .env.example .env
```

3. Configurar IA en `.env`.

Cada agente elige su runner, proveedor y modelo desde la pantalla **Agents** del dashboard. Para GitHub Copilot, define `COPILOT_GITHUB_TOKEN` (fine-grained token con el permiso **Copilot Requests**) o conecta tu cuenta desde la propia pantalla con **Connect with GitHub**.

4. Preparar las evidencias del proyecto legado:

   Coloca el código, los scripts de base de datos y la documentación en `input/code/`, `input/db/` e `input/documentation/`. También se puede importar desde el dashboard un repositorio con `code/` y `db/`; la documentación puede estar en Git o aportarse por separado. Setup pregunta si conservar o reemplazar la documentación local y comprueba la fuente elegida antes de modificar las entradas.

   Las rutas resultantes:

   ```text
   input/code/             codigo legacy
   input/db/               DDL, SQL o scripts de base de datos
   input/documentation/    documentacion funcional/tecnica por modulo/submodulo
   ```

5. Revisar `project.config.json`.

Aqui se configura el proyecto destino: nombre visible, paquetes backend, rutas backend/frontend, puertos, stack, clase principal, rutas legacy y orden de migracion.

6. Configurar o validar el entorno desde el terminal:

```bash
make wizard
make check-fast
```

7. Ejecutar desde la CLI o iniciar el dashboard:

```bash
mg modules
mg start --module <modulo> --submodule <submodulo>
docker compose -f deployment/docker-compose.yml up -d --build mg
```

Comandos auxiliares:

```bash
make wizard      # asistente terminal para .env/project.config.json
make check-fast  # diagnostico rapido
make check       # diagnostico completo, incluyendo tests
```

La CLI `mg` y el dashboard son las interfaces de operación. El asistente de configuración es terminal y está disponible con `make wizard` o `sem-wizard`.

## Limpieza Del Proyecto

La limpieza se realiza exclusivamente desde la CLI. Sin especificar un modo,
`mg clean` equivale a `mg clean --generated-only`. Se puede simular cualquiera
de las opciones con `--dry-run`. La limpieza se rechaza mientras haya una
migración activa.

```bash
mg clean                         # --generated-only (predeterminado)
mg clean --generated-only
mg clean --output-only
mg clean --full

mg clean --generated-only --dry-run
mg clean --output-only --dry-run
mg clean --full --dry-run
```

Antes de limpiar, `mg clean` archiva la trazabilidad de la migración (estado
por submódulo, resúmenes de ejecución y logs de submódulo) en
`output/logs/history/<fecha>/`. Ese directorio se conserva en todos los modos y el
dashboard lo muestra en **History**.

No existe el endpoint `/api/clean` ni un control de limpieza en el dashboard.
El dashboard detecta cambios hechos por una limpieza externa y actualiza su
estado.

## Configuracion Principal

`project.config.json` es la fuente de verdad del proyecto destino:

- coordenadas backend (`group_id`, `artifact_id`, `root_package`, versiones, output path);
- configuracion frontend (`app_name`, output path, estilo);
- rutas legacy (`input/code`, `input/db`, `input/documentation`);
- nombre visible y clase principal de la aplicacion destino.

`.env` contiene credenciales y valores locales no versionados. `orchestration/runtime.config.yaml` referencia esas variables mediante `${...}`.

`orchestration/runtime.config.yaml` es la fuente de verdad runtime:

- agentes activos;
- workflow de agentes;
- runners y plantillas de comandos;
- perfiles de contexto;
- rutas de recetas y reglas de agentes;
- politicas generales de generacion.

El motor ejecuta configuración. No debe contener decisiones hardcodeadas de stack, agentes, modelos o rutas destino.

`orchestration/agents.registry.yaml` queda como metadato de compatibilidad. La lista activa de agentes y sus rutas se leen de `orchestration/runtime.config.yaml`.

## Agentes Activos

Agentes operativos actuales:

```text
analyst
backend
frontend
validator
fix
```

`skill_creator` es un agente auxiliar exclusivo de Create Skill; no participa en las migraciones.

Los prompts ejecutables viven en:

```text
orchestration/recipes/*.yaml
```

Las reglas de rol viven en:

```text
orchestration/agents/*.md
```

Estos Markdown de agentes son operativos: el motor y los agentes los usan como instrucciones, no como documentacion humana duplicada.

## Modelos Y Perfiles De Contexto

El unico runner es `copilot`. Los modelos los ofrece la licencia de GitHub Copilot y se eligen por agente en el dashboard; no hay modelos definidos en `orchestration/runtime.config.yaml`. Los perfiles de contexto (`launcher.context_profiles`) se aplican por id de modelo y, si no hay perfil con ese nombre, se deduce el limite de un sufijo como `32k`.

El perfil seleccionado se inyecta en el prompt del agente para indicarle cuanto contexto puede usar y cuando debe resumir o escribir artefactos compactos.

## CodeGraph

shift88 usa CodeGraph como primera fuente para localizar evidencia tecnica, impacto y relaciones del codigo legacy/generado.

**Bases SQLite.** Hay dos usos de SQLite, independientes entre si:

| Base | Ruta en el contenedor | Contenido | Volumen |
|---|---|---|---|
| Configuracion de shift88 | `/app/output/config/shift88.db` (`SHIFT88_DB`) | Proyecto, agentes, modelos, runners, proveedores, stacks y ajustes del dashboard | volumen de `output` |
| Indice CodeGraph legacy | `/app/pre-migration/codegraph/legacy/.codegraph/codegraph.db` | Simbolos y relaciones del codigo origen | `shift88-codegraph` |
| Indice CodeGraph target | `/app/pre-migration/codegraph/target/.codegraph/codegraph.db` | Simbolos y relaciones del codigo generado | `shift88-codegraph` |

El indice de CodeGraph es regenerable con `make codegraph-sync`; la configuracion no lo es, asi que conviene conservar el volumen de `output`.

Comandos utiles:

```bash
make codegraph-sync
make codegraph-status
codegraph files --path pre-migration/codegraph/legacy
codegraph files --path pre-migration/codegraph/target
```

Targets disponibles:

```bash
make codegraph-init
make codegraph-sync
make codegraph-status
```

Nota: en este entorno CodeGraph usa `.gitignore` para controlar alcance. No se debe ocultar en `.gitignore` codigo fuente real de la herramienta (`scripts/`, `orchestration/`, `tests/`).

## Preparacion Del Proyecto

El preflight se puede validar desde el terminal:

```bash
python3 scripts/check_project.py --skip-tests
```

El chequeo valida dependencias Python, ejecutables externos, layout esperado, alcance de `.gitignore`, configuracion runtime, configuracion de proyecto, estado de CodeGraph. Para incluir tests usa:

```bash
python3 scripts/check_project.py
```

## Estructura Del Repositorio

```text
README.md                         documentacion humana principal
deployment/README_CLI.md                 guia operativa del modo cloud/headless
deployment/docker-compose.yml            compose para build/run cloud
deployment/mg.env.example                variables de entorno para Docker/cloud
deployment/runtime.cloud.example.yaml    plantilla runtime externa para cloud
api/dashboard_api.py              servidor FastAPI (API + dashboard, puerto 8080)
api/dashboard_ui.py               utilidades de normalizacion de logs
dashboard/index.html              SPA del dashboard (vanilla JS, tema oscuro)
.mcp.json                         configuracion MCP para codegraph serve --mcp
pyproject.toml                    dependencias y configuracion de pytest
Makefile                          comandos frecuentes
.env.example                      ejemplo de credenciales/runtime de IA
project.config.json               configuracion del proyecto destino
scripts/headless_engine.py           motor HeadlessMigrator
scripts/migration_core.py            capa embebida con eventos y cancelación
scripts/mg.py                        adaptador CLI `mg`
scripts/agent_config.py              modelo AgentConfig compartido
scripts/setup_wizard.py              asistente terminal de .env y project.config.json
scripts/doc_intake/               pipeline de normalizacion de documentacion
orchestration/runtime.config.yaml runtime de agentes/runners/perfiles
orchestration/agents/*.md         instrucciones operativas por agente
orchestration/recipes/*.yaml      prompts ejecutables por agente
orchestration/skills/*.yaml        politicas compartidas
orchestration/workflows/*.yaml    metadatos de fases del workflow
input/                            evidencia dinamica, no documentacion de la herramienta
output/                           generado, no documentacion de la herramienta
pre-migration/                    cache/artefactos previos, no documentacion de la herramienta
```

## Politica De Markdown

La documentacion humana de la herramienta debe vivir en este `README.md`.

Excepciones necesarias:

- `deployment/README_CLI.md`: guia operativa especifica del modo cloud/headless.
- `orchestration/agents/*.md`: reglas de agente consumidas por el workflow.
- Markdown generado en `input/`, `output/` o `pre-migration/`: evidencia o artefactos de migracion, no documentacion del producto.

No debe existir otro `.md` de documentacion humana. Si aparece, debe consolidarse aqui, en `deployment/README_CLI.md` si es especifico de CLI/cloud, o eliminarse.

## Flujo Para Un Proyecto Nuevo

1. Crear o revisar `.env` con las credenciales de IA.
2. Revisar `project.config.json`.
3. Ejecutar `make wizard` o `sem-wizard` para configurar el proyecto desde el terminal.
4. Preparar `input/code/`, `input/db/` e `input/documentation/` manualmente o importar las entradas desde el dashboard.
5. Ejecutar `make check-fast` y revisar que el readiness sea correcto.
6. Usar `mg modules` para consultar el plan y `mg start --module <modulo> --submodule <submodulo>` para migrar.

`make wizard`, `make check-fast` y `make check` son comandos de soporte para reconfiguración o diagnóstico.

## Reglas Clave

- No escribir en `input/**` salvo accion explicita y confirmada.
- No editar manualmente `output/**` como fuente de verdad.
- Registrar gaps cuando falte evidencia.
- Cada task pack debe tener Scope Manifest con rutas exactas.
- La generacion de DDL/Flyway queda diferida a fase final DBA salvo excepcion explicita.
- Los fixes deben limitarse a defectos concretos validados por `validator`.
