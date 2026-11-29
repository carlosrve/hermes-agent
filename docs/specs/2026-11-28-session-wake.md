# Spec: session wake (kanban, cron y webhook despiertan una sesión local existente)

- Spec owner: Mok. Root kanban: `dev:t_52095b8f` (tenant `hermes-session-wake`).
- Base de código: `upstream/main` `d6ed9a267f` (NousResearch/hermes-agent). Upstream: issue #161120 (nuestro), PR #137411, PR #157028, PR #156499.
- Idioma: el spec va en español; identificadores, código, commits, docs de usuario y PRs van en inglés.
- Este archivo vive solo en la rama del fork `spec/session-wake`. Ningún PR upstream lo incluye.

## 0. Hallazgo que fija la arquitectura

No hace falta un poller nuevo que "reanude en frío" desde cero: upstream ya tiene una puerta durable que ejecuta un turno en una sesión local sin que haya un viewer conectado.

- `gateway/session_bot.py` hace el ingreso de Bot Chat al FIFO de la autoridad del perfil ("viewers never own delivery"). Recibos durables viven en `runtime/bot_live_delivery/`, con idempotencia por `delivery_id` (`tools/bot_live_delivery.py`). Se invoca por RPC `bot_relay.deliver` (`tui_gateway/methods_bot_relay.py`) hacia la autoridad descubierta con `discover_gateway_endpoint`.
- `_target()` resuelve SOLO la sesión con título `Bot Chat`. Después llama a `resolve_local_target(authority, actor, session_id)` y `authority.authorize(actor, ref, 'session:submit')`, que ya son genéricos para cualquier sesión local.
- Cron ya entrega por esa puerta (`cron/scheduler_delivery.py::_deliver_to_bot_chat`). Si la autoridad no está lista, aparca el payload (`cron.bot_chat_legacy.defer`) y lo admite un tick posterior.

**Decisión SW-D1:** generalizar esa puerta para que apunte a una sesión local concreta por `session_id`. Los tres despertadores (kanban, cron y webhook) entregan por ella. No se crea un segundo camino de ejecución, ni una cola paralela, ni un poller que corra turnos por su cuenta.

## 1. Partición (decisión del Gap 2 del lead): opción (a)

Hay tres slice roots apilados, cada uno con su propia cadena RED → GREEN → REVIEW (cross-vendor) → VERIFY → INTEGRATE, sobre un único worktree `/workspace/hermes-agent/.worktrees/session-wake`.

| PR | Rama | Base | Contenido |
|---|---|---|---|
| PR1 | `feat/session-wake-ingress` | `upstream/main` `d6ed9a267f` | Puerta `session_id` (SW-1…SW-9) más el despertador kanban para sesiones no cargadas (SW-10…SW-14) |
| PR2 | `feat/session-wake-cron` | PR1 | `deliver: session:<id>` y `origin` de Desktop (SW-20…SW-24) |
| PR3 | `feat/session-wake-webhook` | PR1 | Modo de ruta `deliver: session` (SW-30…SW-35) |

- PR2 y PR3 quedan gated en el INTEGRATE de PR1. Entre sí son independientes, así que pueden correr en paralelo después de PR1.
- El fix de paridad `fix/tui-kanban-wake-parity` (`85d2e41`) sigue como PR aparte e independiente. PR1 usa `_KANBAN_NOTIFY_KINDS` y `_format_kanban_event_text` tal como estén en su base; si upstream mezcla primero la paridad, PR1 se rebasa sin cambiar los contratos.

## 2. PR1: puerta de ingreso a una sesión (SW-1…SW-9)

- **SW-1 API.** La forma pública en Python es
  `tools.bot_live_delivery.deliver_to_session(profile_home, session_id, message, *, delivery_id, notification_category="result", source)`.
  - Se mantiene la semántica de recibos de `deliver_to_live_owner`: `queued | claimed | settled | failed | cancelled | ambiguous`, y `PreDialError` cuando no se admitió nada.
  - El RPC de la autoridad acepta un `session_id` opcional en `bot_relay.deliver`. Sin `session_id`, el comportamiento actual de Bot Chat queda idéntico (regresión obligatoria).
- **SW-2 Resolución del destino.** Con `session_id` se resuelve `store.lineage.tip(session_id)` y luego `resolve_local_target`. Se exige que la sesión sea local de ESTE perfil. Si el tip pertenece a un lane de mensajería entregado (`handed_off_ref`), la entrega lo sigue, igual que Bot Chat.
- **SW-3 Autorización.** Usa el mismo `authority.authorize(actor, ref, 'session:submit')` y el mismo chequeo de perfil de `_home()`. Un actor de otro perfil recibe `profile_mismatch`, que es final para ese `delivery_id`. No existe entrega cross-profile ni cross-home.
- **SW-4 Estados del destino.**
  - Sesión inexistente o borrada: `not_found`. Es final y el despertador no la reintenta.
  - Sesión archivada: se entrega igual (el archivo es soft-hide). No se des-archiva en este PR.
  - Sesión finalizada o expirada: se entrega reanudando por el camino normal de resume de la autoridad.
  - Sesión ocupada (`session_busy`) o FIFO lleno (`queue_full`): son refusals de estado del dueño, ya listadas en `_OWNER_STATE_REFUSALS`. El pin se retira y se reintenta con el mismo `delivery_id`.
- **SW-5 Exactly-once.** El `delivery_id` es determinista por origen (ver SW-11, SW-21, SW-31). Reenviar el mismo id nunca produce un segundo turno: el mailbox lo deduplica y devuelve el recibo existente. Si el mismo id llega con otro payload, se rechaza (`delivery id already belongs to a different payload`, como cron hoy).
- **SW-6 Límite de concurrencia.** `session_wake.max_concurrent` (default 2) limita cuántos turnos de despertar a sesiones NO cargadas corren a la vez por autoridad. El exceso queda `queued` en el FIFO; nunca se descarta. Una sesión cargada no consume cupo.
- **SW-7 Forma del turno.**
  - El texto entra como turno de sistema o notificación, nunca como burbuja de usuario. Se reutiliza el patrón `display_kind` de `tui_gateway/session_notifications.py`, con un `display_kind` nuevo `session_wake` y `display_metadata = {source, origin_id}`.
  - El turno no se atribuye al humano: se usa un `author` de bot con el mismo mecanismo que `delivery_turn_author`.
  - `notification_category="diagnostic"` mantiene muda la respuesta, igual que Bot Chat.
- **SW-8 Payload no confiable.** El contenido se enmarca con la misma idea que `bot_chat_message`: encabezado `[<source> "<name>" — automated event, not the user. Review it and act on anything that needs action.]`. Además pasa por redacción (`_redact_cron_payload` o equivalente) y tiene un tope de tamaño, `_PRODUCER_MAX_CHARS`.
- **SW-9 Observabilidad.** Cada admisión, refusal o duplicado deja una línea de log con `source`, `session_id`, `delivery_id` y estado. No se loguea el contenido.

### Despertador kanban de sesiones no cargadas (SW-10…SW-14)

- **SW-10 Actor.** Un único loop a nivel de proceso en la autoridad local (`hermes serve`). Recorre `kanban_notify_subs` con `platform="tui"` y cuyo `chat_id` NO es una sesión viva en `_sessions` de ese proceso. Las sesiones vivas siguen con su poller por sesión actual, sin cambios.
  - Cadencia: `_KANBAN_POLL_SECONDS`.
  - Kinds: `_KANBAN_NOTIFY_KINDS`. El formato y el texto son los de `_format_kanban_event_text`.
  - Solo atiende subs cuyo `chat_id` existe en el `state.db` de su propio perfil. Las demás las ignora: les toca a otra autoridad.
- **SW-11 Orden admitir-luego-reclamar.**
  - Para cada sub con eventos no vistos: `delivery_id = kanban_wake_id(board_slug, task_id, platform, chat_id, thread_id, first_event_id, last_event_id)`, con la serialización canónica de SW-15. Con un solo evento, `first_event_id == last_event_id`. *(Reemplaza la fórmula anterior `sha256(..., event_id)[:64]`; ver D-SW-2.)*
  - Primero `deliver_to_session`; después se avanza el cursor con el reclamo atómico existente.
  - Un crash entre admitir y reclamar re-admite el mismo id, que queda deduplicado por SW-5. Ningún evento se pierde y ningún turno se duplica.
  - Si el poller por sesión y el loop de proceso compiten (por ejemplo, la sesión se abre a mitad del tick), el reclamo atómico más el id determinista garantizan una sola entrega.
- **SW-12 Coalescencia.** Varios eventos no vistos de la MISMA sub (mismo `board_slug`, `task_id`, `platform`, `chat_id`, `thread_id`) en un tick van en una sola entrega, con un texto por evento en orden de `event_id`. No se coalescen subs distintas aunque apunten a la misma sesión: cada sub tiene su propia entrega y su propio cursor. El `delivery_id` usa el rango `(first_event_id, last_event_id)` de SW-11. Esto es compatible con la intención de #156499.
- **SW-13 Refusals finales** (`not_found`, `profile_mismatch`, `permission_denied`): aplican SOLO a subs que el loop ya reconoció como propias en ese tick, es decir, cuyo `chat_id` existía en el `state.db` de su perfil al escanear (SW-10) y cuya entrega devolvió una de esas refusals (por ejemplo, la sesión se borró entre el escaneo y la admisión). En ese caso se avanza el cursor y se elimina la sub (`remove_notify_sub`), y el log deja la razón. Una sub cuyo `chat_id` NO existe en el `state.db` propio al escanear se ignora por SW-10: no se llama a `deliver_to_session`, no se avanza su cursor y no se elimina (puede ser de otra autoridad). La limpieza de subs huérfanas de sesiones ya borradas queda fuera de este PR (D-SW-1). Las refusals de estado del dueño se reintentan el próximo tick sin avanzar el cursor.
- **SW-15 Serialización canónica de ids.** Todo `delivery_id` de esta serie es `hashlib.sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()` (64 caracteres hex, sin truncar), donde `parts` es una lista JSON cuyo primer elemento es una etiqueta de origen:
  - kanban (SW-11): `["kanban", board_slug, task_id, platform, chat_id, thread_id, first_event_id, last_event_id]`. `thread_id` ausente o vacío se serializa como `null`; los `event_id` como enteros JSON.
  - cron (SW-21): `["cron", source_home, job_id, execution_id, session_id]`, con `source_home` como ruta absoluta resuelta.
  - webhook (SW-31): `["webhook", route_name, delivery_header_id]`.
  Las pruebas pueden afirmar el valor exacto calculándolo en el test con esta fórmula, además de la identidad en reintentos.
- **SW-16 Punto de entrada probable (un tick).** El loop de SW-10 es una envoltura delgada sobre una función pública y síncrona, que las pruebas llaman directamente sin servidor, hilos ni `sleep`:
  ```python
  # tui_gateway/session_wake.py (módulo nuevo)
  @dataclass(frozen=True)
  class WakeResult:
      board: str; task_id: str; platform: str; chat_id: str; thread_id: str | None
      first_event_id: int; last_event_id: int; delivery_id: str
      outcome: str   # "delivered" | "duplicate" | "ignored_foreign" | "final_removed" | "retry"
      status: str    # recibo/refusal de deliver_to_session ("" si no se llamó)

  def kanban_wake_tick(*, profile_home: Path, loaded_session_ids: Collection[str] = (),
                       boards: Iterable[str] | None = None,
                       deliver: Callable[..., Any] | None = None) -> list[WakeResult]: ...

  def start_kanban_wake_loop(*, profile_home: Path, loaded_session_ids: Callable[[], Collection[str]],
                             interval: float = _KANBAN_POLL_SECONDS) -> Callable[[], None]: ...  # devuelve stop()
  ```
  - `boards=None` recorre `list_boards(include_archived=False)`; si no, solo esos slugs. Usa `list_notify_subs` y `unseen_events_for_sub` de `hermes_cli/kanban_db_notify.py` y el reclamo atómico existente.
  - `loaded_session_ids`: subs cuyo `chat_id` está ahí se saltan sin `WakeResult` (las atiende el poller por sesión).
  - `deliver=None` usa `tools.bot_live_delivery.deliver_to_session`; las pruebas inyectan un fake con la misma firma (`profile_home, session_id, message, *, delivery_id, notification_category, source`) que devuelve un recibo o lanza la refusal correspondiente.
  - La propiedad (SW-10/D-SW-1) se decide leyendo `profile_home/state.db`.
  - Un `WakeResult` por sub procesada (coalescida, SW-12), en orden `(board, task_id, chat_id)`.
  - `start_kanban_wake_loop` lo cablea `hermes serve`; RED NO lo prueba salvo que exista y devuelva un `stop` invocable sin bloquear. El E2E de §5 puede usar `kanban_wake_tick` con el `deliver` real contra una autoridad de prueba ya existente en los fixtures de `tests/tui_gateway/test_bot_relay_methods.py`.
  - Estos nombres son contrato público para RED; el resto de la estructura interna es libre para GREEN.
- **SW-14 Archivo de la tarjeta.** Se mantiene la regla actual: la sub se elimina solo cuando la tarjeta pasa a `archived`.

## 3. PR2: cron (SW-20…SW-24)

- **SW-20** Agrega el token de entrega `session:<session_id>`: se parsea al lado de `parse_bot_chat_deliver_token`, se valida en `cron/scheduler_preflight.py` y se acepta en `cron/job_args.py`.
- **SW-21** La entrega usa `deliver_to_session` con `delivery_id` canónico de SW-15 (origen `cron`). Es la misma construcción que `_deliver_to_bot_chat`, con la misma lógica de recibos y la misma ruta de aparcado (`defer`) cuando la autoridad no está lista.
- **SW-22** `deliver: origin` en un job creado desde una sesión Desktop o TUI se resuelve a `session:<origin.chat_id>`. Hoy esos jobs quedan con `origin=None` y caen a home o Telegram. El job debe guardar `origin={platform: "tui", chat_id: <session_id>}` al crearse desde esa sesión. Un job existente sin origin no cambia de comportamiento.
- **SW-23** El job y la sesión destino deben ser del mismo perfil. Si no lo son, preflight lo rechaza al crear el job, y la entrega rechaza con `profile_mismatch` en tiempo de ejecución.
- **SW-24** El framing es el de `bot_chat_message`, que ya existe, con la categoría `diagnostic` para fallos.

- **SW-25 Contrato probable de PR2** (nombres públicos para RED; lo demás es libre):
  - `cron.scheduler_delivery.parse_session_deliver_token(part: str) -> Optional[str]`: devuelve el `session_id` de `"session:<id>"`; `None` para cualquier otro token, incluido `"session:"` vacío.
  - `cron.scheduler_delivery.deliver_to_session_target(job: dict, content: str, session_id: str, *, deliver: Callable | None = None) -> dict`: entrega con `delivery_id` SW-15 (origen `cron`, `execution_id = job["_bot_chat_run_id"]`, la misma clave de ejecución que ya usa `_deliver_to_bot_chat`). Guarda el recibo en `job["_session_delivery_receipts"][session_id]` y devuelve ese recibo. `deliver=None` usa `tools.bot_live_delivery.deliver_to_session`; las pruebas inyectan un fake con la firma de SW-1. Si la autoridad no está lista, aparca con el mismo `cron.bot_chat_legacy.defer` (recibo `queued`).
  - `origin` desde una sesión local: `_creator_target()` (`cron/job_args.py`) devuelve `session:<id>` cuando `HERMES_CRON_AUTO_DELIVER_PLATFORM` es `tui` o `desktop`, con `HERMES_CRON_AUTO_DELIVER_CHAT_ID=<session_id>`. Las demás plataformas no cambian.
  - Preflight (`cron/scheduler_preflight.py`) rechaza `session:<id>` cuando la sesión no existe en el `state.db` del perfil del job, con un error que nombra el token.

## 4. PR3: webhook (SW-30…SW-35)

- **SW-30** Agrega `deliver: session` a las rutas, con `deliver_extra: {session_id: <id>}`. Es estático en la config de la ruta. El registro dinámico de watches desde una sesión (#161120 parte 2) queda FUERA de este PR y se menciona en el PR como trabajo siguiente.
- **SW-31** `delivery_id` canónico de SW-15 (origen `webhook`). El id de entrega sale de `X-GitHub-Delivery`, `X-Gitlab-Event-UUID`, `svix-id` o `webhook-id`. Un webhook reintentado con el mismo id no produce un segundo turno.
- **SW-32** `deliver: session` exige una ruta autenticada (HMAC o token). `INSECURE_NO_AUTH` no puede usarse con `deliver: session`, y la config inválida falla al cargar. La sesión debe pertenecer al perfil del gateway que sirve la ruta (SW-3).
- **SW-33** El modo filtro (`--script`) se respeta: si el script no imprime nada, no hay entrega. Si imprime algo, esa salida es el mensaje, enmarcado por SW-8.
- **SW-34** No duplica #137411. Ese PR sigue cubriendo orígenes de mensajería vía MCP; este, sesiones locales. La descripción del PR explica cómo convergen: ambos terminan en una entrega a una sesión existente.
- **SW-35** No usa `async_rewake` (#157028): ese PR despierta la sesión que disparó un hook, no una sesión elegida por un evento externo. Si aterriza, se documenta la relación.

- **SW-36 Contrato probable de PR3:**
  - Ruta: `deliver: "session"` con `deliver_extra: {"session_id": "<id>"}`. `deliver: session` siempre entrega directo, como `deliver_only`: el prompt renderizado, o la salida del `--script`, ES el mensaje que entra en la sesión. No se crea una corrida de agente ni una sesión nueva.
  - `_validate_route` (`gateway/platforms/webhook.py`) lanza `ValueError` al cargar si: falta `session_id`; el secret es `INSECURE_NO_AUTH` o no es usable; o la ruta combina `cron_job` con `deliver: session`.
  - `_header_delivery_id` también acepta `X-Gitlab-Event-UUID`, con prioridad después de `X-GitHub-Delivery`.
  - La entrega pasa por una rama `session` de `_direct_deliver` que llama a `deliver_to_session(profile_home, session_id, message, delivery_id=<SW-15 origen webhook>, notification_category="result", source="webhook")`. Las pruebas la parchean en `tools.bot_live_delivery`.
  - Las pruebas usan el cliente aiohttp que ya usan los tests de `tests/gateway/` para webhooks.

## 5. Pruebas obligatorias (para el RED)

Hay unitarias por contrato más una de punta a punta por flujo, todas en `scripts/run_tests.sh`:

**Entorno fijo** (no regenera nada; verificado con el perfil tester, 28 passed en `tests/tui_gateway/test_bot_relay_methods.py`):
`env -u __HERMES_ACTIVATED HERMES_PYTHON=/var/hermes/installs/c957706a0562ba2b/test-environment/gen-57b4dd35ee8b4eb2a6259772b1b975e8/venv/bin/python scripts/run_tests.sh <paths>`. La salida debe mostrar `▶ not activated — using HERMES_PYTHON`. Si ese intérprete deja de existir, bloquear (no regenerar).

- **PR1 E2E:** sesión local creada y NO cargada en el proceso → evento kanban `completed` en una sub `tui` → se ejecuta exactamente un turno en esa sesión, con `display_kind=session_wake`. Se repite simulando un crash entre admitir y reclamar: sigue habiendo un solo turno.
- **PR1:** Bot Chat sin `session_id` queda sin cambios (regresión); `profile_mismatch`; `not_found` por borrado entre escaneo y admisión elimina la sub (SW-13); sub con `chat_id` ajeno se ignora sin tocar cursor ni sub (SW-10); `queue_full` reintenta con el mismo id; el límite SW-6; `delivery_id` exacto según SW-15.
- **Controles de regresión:** las pruebas que fijan comportamiento existente (la regresión de Bot Chat de SW-1, y cualquier otra que pase en la base a propósito) se reportan aparte como *controles en verde esperados*, no cuentan en el total RED. El criterio "toda prueba nueva en RED" aplica solo a las pruebas de comportamiento nuevo.
- **PR2 E2E:** job con `deliver: session:<id>` → un turno en la sesión. `origin` desde Desktop → mismo resultado. Perfil cruzado rechazado en preflight.
- **PR3 E2E:** POST firmado a una ruta `deliver: session` → un turno. El mismo `X-GitHub-Delivery` dos veces → un solo turno. Ruta `INSECURE_NO_AUTH` con `deliver: session` → error de config.
- Gate final por PR: `scripts/run_tests.sh tests/tui_gateway/ tests/cron/ tests/gateway/ tests/tools/`, sin tests existentes debilitados.

## 6. Documentación y entrega

- Docs de usuario en inglés en `website/docs` (webhooks, cron y kanban), cada uno en su PR.
- Las descripciones de PR siguen `.github/PULL_REQUEST_TEMPLATE.md`. Cada una enlaza #161120 y explica la relación con #137411, #157028 y #156499.
- Los borradores van en `/workspace/hermes-repo/docs/upstream/2026-11-28-session-wake-pr{1,2,3}.md`, más un borrador de comentario de diseño para #161120 (`...-issue-comment.md`) que presente la serie.
- Nada se publica upstream: Mok revisa y publica.

## 7. Aclaraciones posteriores (respuesta al bloqueo del RED `t_25fc0542`)

- **D-SW-1** (SW-10 vs SW-13): la propiedad se decide por existencia del `chat_id` en el `state.db` propio al escanear. Ausente al escanear = ajena, se ignora. `not_found` final solo para el borrado que ocurre después del escaneo. Las subs huérfanas quedan para un PR posterior.
- **D-SW-2** (SW-11/SW-12): ids canónicos según SW-15. La coalescencia es por sub, no por sesión. Reemplaza la fórmula `sha256(...)[:64]` de la versión `d4ab192`.
- **D-SW-3** (§5): los controles de regresión se reportan como verdes esperados, separados del total RED.
- **D-SW-4** (RED segundo bloqueo): SW-16 fija el punto de entrada `kanban_wake_tick` y su resultado `WakeResult`. Entorno: las tarjetas corren `scripts/run_tests.sh` con `HERMES_PYTHON` fijo (ver §5) para no regenerar el entorno.
- **D-SW-5** (paralelismo): RED de PR2 y RED de PR3 se congelan ya, contra SW-25 y SW-36, en sus propios worktrees desde la base `d6ed9a267f` (fakean `deliver_to_session`). Sus GREEN esperan al INTEGRATE de PR1 y rebasan la rama RED sobre `feat/session-wake-ingress`.
- **D-SW-6** (GREEN-1, bloqueo de alcance): SW-1/SW-7 requieren cambios nativos de esquema. Se autorizan solo para PR1:
  - `tui_gateway/contracts/canonical_projections.py`: `source` opcional en `CanonicalBotDeliverParams`.
  - Los artefactos generados, regenerados únicamente con `scripts/gen_gateway_contracts.py` (nunca a mano; `tests/tui_gateway/contracts/test_generated.py` debe pasar).
  - `gateway/response_filters.py`: `session_wake` entra en `PRODUCER_NOTICE_DISPLAY_KINDS` (es un aviso de máquina como `process_complete`, no una burbuja de usuario), y la proyección persistida conserva `display_metadata`.
  - `gateway/session_automation.py`: validación, `_AUTOMATION_METADATA` y `snapshot_local_automation` aceptan y persisten `display_metadata = {source, origin_id}`, solo para `display_kind=session_wake`.
  - `gateway/session_controls.py`: solo si la validación de parámetros canónicos lo exige.
  - No se crea una ruta de ejecución paralela.
- **D-SW-7** (GREEN-1, segundo bloqueo, SW-6): **SW-6 queda DIFERIDO, fuera de PR1.** El límite de concurrencia exigiría tocar el scheduler nativo (`gateway/session_authority.py`: `_schedule`, `_claim_next`, `_drain`), y eso agranda el PR y su riesgo de revisión upstream. El FIFO nativo ya serializa por sesión. En PR1 no hay límite global de despertares fríos. Se propondrá como PR de seguimiento después de la serie, y la descripción de PR1 lo menciona como trabajo futuro. TESTONLY retira `test_sw6_s7_two_cold_slots_queue_third_but_loaded_target_runs` y cualquier otra aserción de `session_wake.max_concurrent`; la documentación de GREEN-2 no debe anunciar `session_wake.max_concurrent`.
- **D-SW-8** (GREEN-2, SW-13): defecto de fixture en `tests/tui_gateway/test_session_wake_kanban_watch.py:261`. La llamada correcta es `local.db.sessions.delete(session_id, media_root=str(local.home / "media"))`. TESTONLY corrige solo esa llamada; la aserción no cambia.
- **D-SW-9** (REVIEW PR1 ronda 1, CHANGES sobre `947bfad735`, comentario 6441 de `t_bb338c64`). Ronda de correcciones, alcance solo PR1:
  1. **SW-11 replay (blocker 1).** Si un crash ocurre entre admitir y reclamar y luego llegan eventos nuevos, el rango cambia y el id cambia. Antes de admitir, el watcher sondea los ids de prefijo `[first..k]` para cada `k` del rango previo ya admitido; si uno está admitido, avanza el cursor con CAS hasta `k` y entrega solo `(k..last]`. Garantía: un evento nunca produce dos turnos tras un crash. Requiere RED nuevo.
  2. **SW-3 puente (blocker 2, privado, ver SECURITY.md).** `methods_bot_relay.py` rechaza `source` y rechaza cualquier `session_id` que no sea el pin de Bot Chat del objetivo. `source` y `session_id` son parámetros de productor interno, no de cliente gateway. Requiere RED nuevo.
  3. **SW-13 reintentos (major 3).** Solo `_OWNER_STATE_REFUSALS` se reintentan. Con recibo ya existente se avanza el cursor sin reenviar. Otras refusals (`invalid_params`, `admission_conflict`, `unknown_execution`) avanzan el cursor y se registran, sin eliminar la sub.
  4. **SW-7 categoría (major 4).** Se respeta la categoría validada en `session_bot.py:929`; no se fuerza `diagnostic`. El watcher kanban sigue pasando `diagnostic` explícito.
  5. **Carrera con el poller por sesión (major 5).** DECISIÓN: no se unifica el id entre poller y watcher (cambio fuera de PR1). El watcher vuelve a comprobar `loaded` justo antes de admitir y, si el CAS posterior falla, lo registra y no reintenta. La garantía documentada se reduce a: «una vez por evento, salvo que la sesión se cargue durante la ventana de admisión de un tick; entonces puede verse una notificación informativa duplicada». `kanban.md:1320` ya no dice «at-most-once» sin esa salvedad. Test: el recheck de `loaded` evita la admisión; el CAS fallido no lanza.
  6. Nits: quitar imports sin uso en `session_wake.py`; el recibo 0600 puede guardar el mensaje crudo (documentarlo, el turno y los logs ya van redactados); el header `"<name>"` queda como está.
  Los tests del TESTONLY previo (`63a94edc78`) siguen vigentes. VERIFY `t_3ad29118` sobre `947bfad735` queda obsoleto: el nuevo VERIFY lo sustituye.
- **D-SW-10** (TESTONLY-2 `t_596146ff`, aclaración de D-SW-9.3): «recibo existente» = el recibo 0600 propio del watcher, escrito DESPUÉS de que `deliver` devolvió. Solo si ese recibo existe para el `delivery_id` se avanza el cursor sin reenviar. Si el crash ocurre DENTRO de `deliver` (admitido, sin recibo del watcher), el replay reenvía con el mismo id y el mailbox responde `duplicate` de forma idempotente: eso es SW-11 y el test congelado `test_sw11_s2_admitted_then_unclaimed_replay_runs_one_turn[crash-before-claim]` (`calls == [key, key]`) sigue vigente, sin cambios. El RED nuevo de D-SW-9.3 debe construir el caso con recibo del watcher ya escrito (p. ej. crash tras `deliver` y antes del CAS del cursor, o cambio de título con recibo presente) y afirmar una sola llamada a `deliver` en el segundo tick.
- **D-SW-11** (REVIEW-2 `t_22a4f14d`, CHANGES sobre `2a61accc89`, comentario 6466). Ronda 3, alcance solo PR1. Decide Mok (spec owner):
  1. **B1, prefijo admitido sin recibo del watcher.** Se estrecha D-SW-10: para un prefijo `k < last` del rango previo, evidencia de admisión = recibo del watcher O registro del mailbox (`_already_admitted(home, key)`). El caso `k == last` NO cambia: se reenvía con el mismo id y el mailbox responde `duplicate` (test congelado `crash-before-claim`, `calls == [key, key]`, sigue vigente). Garantía D-SW-9.1 intacta: un evento nunca produce dos turnos.
  2. **B2, refusals en el cable real.** El watcher clasifica también `GatewayRPCError` (el `deliver_to_session` de producción pasa por `_authority_rpc`) usando `exc.data.get('reason') or str(exc)` con las mismas tablas que `AuthorityRefusal`. Así D-SW-9.3 y SW-13 se cumplen en producción, no solo con dobles en proceso.
  3. **M1, recheck de `loaded`.** El recheck del límite de admisión (D-SW-9.5) evalúa una vista viva (callable), no el snapshot-tupla por tick de `loaded_session_ids()`.
  4. **Nit 1.** `kanban.md` documenta que el mensaje crudo reside en dos archivos 0600 (registro del mailbox y recibo del watcher). Nits 2 y 3: sin cambio.
  5. **Método (RED por entrada de producción).** Cada RED nuevo entra por el seam de producción: B1 con el mailbox real (`deliver_to_session` y respuesta perdida / crash antes del recibo del watcher); B2 levantando `rpc_error(...)` desde `mailbox.authority_delivery`; M1 capturando el callable de `start_process_kanban_wake()` y abriendo la sesión durante el escaneo. Sondas de referencia del revisor: `/var/hermes/profiles/reviewer/cache/scratch/t_22a4f14d/` (`test_review2_probes.py`, `test_review2_wire.py`, `test_review2_loaded.py`). Los tests de `63a94edc78` y `173f6b04ce` siguen vigentes.
- **D-SW-12** (REVIEW-3 `t_693fdd01`, CHANGES sobre `c61d8364ab`, comentario 6488, B3). Ronda 4, alcance solo PR1. Decide Mok (spec owner). Estrecha D-SW-11.2:
  1. **B3, solo los rechazos conocidos son rechazos.** Un `GatewayRPCError` del cable cuenta como rechazo de la autoridad únicamente si su razón (`exc.data.get('reason') or str(exc)`) pertenece a `_FINAL_REFUSALS`, a las razones de estado del dueño o al trío D-SW-9.3 (`invalid_params`, `admission_conflict`, `unknown_execution`). Cualquier otra respuesta del cable (`request_failed`/`-32603 internal error`, `unknown_method`, un código JSON-RPC ≤ -32000, error sin `data`) tiene resultado desconocido: el cursor NO avanza, la sub se conserva y el resultado es `retry`. El reintento es seguro porque el reenvío con el mismo id es idempotente (`duplicate`). Se respeta el invariante del módulo: nunca reconocer una admisión de resultado desconocido. La ruta en proceso `AuthorityRefusal` conserva su manejo.
  2. **Nit 1 (doc).** `kanban.md` no debe decir que un crash se responde «sin reenviar ese rango» cuando solo hay registro del mailbox y `k == last`: se reenvía con el mismo id y el mailbox responde `duplicate`; el usuario ve un solo turno.
  3. **Método.** RED por el seam de producción: `rpc_error({"code": -32603, "message": "internal error"})` levantado desde `mailbox.authority_delivery` a través de `deliver_to_session` real, más `unknown_method` y un error sin `data`; cada caso afirma 1 llamada a `deliver`, cursor sin avanzar, sub conservada, resultado `retry`, y que el siguiente tick reenvía con el mismo id. Los RED de B2 (8/8) y los de B1/M1 siguen vigentes. Sonda de referencia: `/var/hermes/profiles/reviewer/cache/scratch/t_693fdd01/test_review3_probes.py` (P12). Nit 2 del revisor (lecturas del prefijo) sin cambio.
- **D-SW-13** (VERIFY-4 `t_db99e941`, bloqueo comentario 6513, aclaración de contrato de ejecución). Decide Mok (spec owner), sin cambio de alcance del PR:
  1. **Scratch.** El `$TMPDIR` del tester (`/var/hermes/profiles/tester/cache/scratch`) ES el scratch autorizado: la prohibición «no tocar `/var/hermes/profiles/*`» cubre el estado real (`config.yaml`, `state`, `sessions`, `cron`, `skills`, `memories` de cualquier perfil), no el subárbol `cache/scratch` propio. La casa desechable va en `$TMPDIR/verify-home-<task>`.
  2. **Fixtures.** Los `config.yaml` sintéticos que el gate sin filtrar escribe dentro de la casa desechable/`tmp_path` están autorizados; siguen prohibidos los `config.yaml` reales (perfiles, `/var/hermes`, `/srv/hermes/prod`).
  3. **Congelación acumulativa.** La línea base no es el RED raíz `e16b1c6cdd` sino la acumulativa autorizada: `git diff --name-only e16b1c6cdd..HEAD -- tests/` debe listar solo archivos tocados por los commits tester `63a94edc78`, `173f6b04ce`, `1295376367` y `e523de5cf6`, y `git log e16b1c6cdd..HEAD --format=%h -- tests/` solo esos cuatro SHAs (cero commits de dev en `tests/`). Reportar `tests_diff_vs_red` como la lista de esos commits y archivos, no `[]`; cualquier otro commit o archivo en `tests/` es FAIL.
  4. **Doc audit.** La discrepancia kanban.md:1320 vs session_wake.py:153-163 es el Nit 1 de D-SW-12.2: si el head aprobado aún la contiene, se reporta `supported: false` y el veredicto lo decide el spec owner (no se arregla en VERIFY).
- **D-SW-14** (PR3 GREEN, SW-33/SW-36): el mensaje de sesión es el **stdout literal del script**: redactado y con `strip()`, como ya lo produce el runner nativo, **no** un objeto reconstruido. Se elige extender el runner y no definir un contrato normalizado, porque el payload transformado es ambiguo (un JSON con la clave `script_output` no se distingue del caso texto) y ejecutar el script dos veces repetiría sus efectos.
  - Extensión autorizada, solo para PR3, en `gateway/platforms/webhook_filters.py`: `RouteScriptResult(NamedTuple)` con `keep: bool`, `payload: Optional[dict]` y `stdout: str`, más el método `WebhookRouteProcessor.run_route_script_detailed(script_value, payload) -> RouteScriptResult`. Contiene la lógica actual. `run_route_script` queda con la misma firma y el mismo comportamiento, y delega devolviendo `(keep, payload)`. Los demás modos `deliver` no cambian.
  - En `gateway/platforms/webhook.py`, solo la rama `deliver: session` usa `run_route_script_detailed`. Si hubo `--script` y `keep`, el mensaje es `result.stdout` (texto o JSON, byte a byte). Sin `--script`, es el prompt renderizado. `[SILENT]`, `__hermes_ignore__`, stdout vacío y rc≠0 no entregan nada (SW-33).
  - RED nuevo, a cargo del tester (TESTONLY): (a) un script que imprime un objeto JSON entrega exactamente ese texto; (b) un JSON que contiene la clave `script_output` entrega el JSON completo, no el campo; (c) `run_route_script` mantiene su contrato de 2 valores.
  - Línea base de evidencia de PR3: el diff de producto se mide contra el head del RED/TESTONLY (`955072440a` o el TESTONLY nuevo), no contra `c185f15268`. Los tests deben quedar idénticos byte a byte al head del TESTONLY.
- **D-SW-15** (PR2 GREEN, salud de código): `scripts/check` es obligatorio y no se pide excepción. `cron/scheduler_delivery.py` pasaría de 2000 líneas (FILE_LINES) y `_deliver_result` de CC 20. Se aplica el remedio que prescribe el propio check: **un módulo temático nuevo, `cron/session_delivery.py`**, autorizado solo para PR2.
  - Contiene `parse_session_deliver_token`, `deliver_to_session_target`, la normalización de recibos y rechazos y la fase de despacho a sesión que hoy estaría dentro de `_deliver_result`, como helper, para que su CC quede ≤ 20.
  - `cron/scheduler_delivery.py` reexporta los dos nombres públicos (`from cron.session_delivery import parse_session_deliver_token, deliver_to_session_target`, en `__all__` si el módulo lo usa). El contrato congelado `cron.scheduler_delivery.<nombre>` no cambia.
  - Si una prueba congelada parchea un símbolo en `cron.scheduler_delivery` que el módulo nuevo debe respetar, el módulo lo resuelve en tiempo de llamada a través de `cron.scheduler_delivery`. Si eso no basta, se bloquea; los tests no se tocan.
  - El BLE001 (`except Exception` ciego en `_deliver_result`) se corrige con una excepción acotada o con `logger.exception`.
  - Nada de eso borra ni comprime documentación ajena. `scripts/check --base c185f15268` debe quedar en `ok`. El allowlist de PR2 queda en 6 archivos: los 5 anteriores más `cron/session_delivery.py`.
- **D-SW-14.1** (aclara D-SW-14, a pedido del TESTONLY): el marco de SW-8 **se mantiene**. «Literal» se refiere al **cuerpo** dentro del marco: el `message` que recibe `deliver_to_session` es exactamente el marco de SW-8 aplicado al stdout literal. El test existente `test_sw33_script_output_is_framed_session_message` no cambia. Los RED nuevos (a) y (b) comprueban que el cuerpo enmarcado es byte a byte el stdout, es decir, el JSON completo con su formato y orden. Para hacerlo usan el mismo helper de marco que ya usa el test existente, o comparan contra el mensaje que produce el marco para ese stdout; no reconstruyen el JSON ni comparan contra un objeto parseado.
- **D-SW-16** (REVIEW-2 de PR2, M1 y M2):
  - **M2, error del spec:** la premisa de SW-22 («los jobs creados desde Desktop/TUI quedan con `origin=None`») es falsa. Las sesiones canónicas Desktop/TUI/CLI fijan `platform="local"` y `chat_id=<session_id>`, y upstream ya entrega `deliver: origin` como **nota** local, no como turno (contrato fijado en `tests/gateway/test_local_chat_delivery.py`). Se elige la opción (b): **SW-22 se re-acota.** El origin local sigue siendo una nota, sin cambios. Para que un cron despierte una sesión con un turno hay que usar `deliver: session:<id>` explícito (SW-20/SW-21). Se retiran el código que solo se activa con `HERMES_SESSION_PLATFORM` en `tui`/`desktop` (`cron/job_args.py`, `cron/scheduler_delivery.py`), sus tests RED de SW-22 (incluido el parámetro `desktop-origin` del E2E) y las frases de `cron.md` y de los docstrings que lo prometen. La descripción del PR lo menciona como posible seguimiento: un `deliver: origin` opt-in que haga turno, para discutirlo con los mantenedores.
  - **M1:** `last_delivery_queued` persiste solo `{delivery_id, status}`, igual que Bot Chat. Nunca persiste `message`, `reply`, `profile_home`, `admission_id`, `session_id` ni `target_state`. RED nuevo: tras una entrega a sesión, las claves persistidas en el job store son exactamente `{delivery_id, status}` y el cuerpo no aparece en `jobs.json`.
  - **Nits** que entran en la corrección: N1, reusar las tablas de rechazo de `tui_gateway/session_wake.py` en lugar de duplicarlas; N2, quitar las líneas en blanco ajenas; N3, que `tools/cronjob_tools.py` no diga «queued for Bot Chat» cuando el destino es `session:`. El doble marco (SW-8 + SW-24) se mantiene.
  - **Regla nueva para todo GREEN:** antes de entregar, auditar cada frase nueva de la documentación de usuario contra el código y una prueba. Una frase sin respaldo no se entrega.
- **D-SW-17** (PR2 TESTONLY-2 `t_fbd9a453`, bloqueo comentario 6588). Decide Mok (spec owner), sin cambio de alcance:
  - El spec de esta serie es **un solo archivo**: `docs/specs/2026-11-28-session-wake.md`. Los requisitos son los `SW-n` de sus secciones y las decisiones son los `D-SW-n` de §7. **No existen** `requirements.md`, `design_decisions.md` ni escenarios Gherkin numerados y no se crean: el diseño es ese archivo (TESTONLY-1 ya corrió así).
  - Contrato de TESTONLY-2: las cinco instrucciones del cuerpo de la tarjeta + D-SW-16 (M1, M2, N3). Cada test nuevo cita en su docstring el `SW-n`/`D-SW-n` que cubre (SW-20/21/22 y D-SW-16). Retomar desde el baseline ya ejecutado (HEAD `c98f68edcf`, 50 passed).
- **D-SW-18** (PR2 TESTONLY-2 `t_fbd9a453`, 2.º bloqueo por el contrato del tester). Se matiza D-SW-17: el spec normativo sigue siendo el archivo único, pero se publican vistas derivadas `docs/specs/session-wake/requirements.md` (escenarios SC-22.1, SC-22.2, SC-21.1, SC-N3.1) y `docs/specs/session-wake/design_decisions.md` para satisfacer el contrato del tester. No hay cambio de alcance.
- **D-SW-19** (PR2 GREEN-2 `t_82bf4ca7`, bloqueo comentario 6598). Decide Mok (spec owner), sin cambio de alcance: el HEAD esperado `c98f68edcf` del cuerpo de la tarjeta quedó obsoleto. La base correcta es el `head_sha` del TESTONLY-2 (`t_fbd9a453`), es decir `c999966dc4` en `feat/session-wake-cron` (`c98f68edcf` es su ancestro). El dev retoma desde `c999966dc4`; el resto del contrato de la tarjeta y D-SW-16 no cambia. Si el HEAD no es `c999966dc4` con árbol limpio, bloquea.
- **D-SW-17** (Carlos, 2026-11-29): (1) D-SW-16 se confirma: el cron despierta una sesión solo con `deliver: session:<id>` explícito. (2) Antes de abrir cada PR upstream, su historia se une en commits lógicos, con un árbol final idéntico byte a byte al aprobado. Se publica en una rama nueva del fork, sin force-push, y la rama anterior queda como archivo:
- **D-SW-20** (PR2 VERIFY-2 `t_37c6c894`, bloqueo comentario 6617). Decide Mok (spec owner), sin cambio de alcance: el HEAD esperado `c98f68edcf` del cuerpo de la tarjeta quedó obsoleto (misma causa que D-SW-19). VERIFY-2 verifica el head de GREEN-2 final `997135118b` (tree `1860987657`) en `feat/session-wake-cron`, que descansa sobre TESTONLY-2 `c999966dc4`. Si el HEAD no es `997135118b` con árbol limpio, bloquea. El resto del contrato de la tarjeta no cambia.
- **D-SW-21** (PR3 DOCFIX follow-up `t_4d351dec`, bloqueo comentario 6650). Decide Mok (spec owner), sin cambio de alcance. El tester tiene razón: el workspace de la tarjeta es scratch, sin repo. Contrato: trabajar en el worktree `/workspace/hermes-agent/.worktrees/session-wake-webhook`, rama `feat/session-wake-webhook`, base HEAD `aa1299b6fc` (tree `4314ac2e4a`), árbol limpio o bloquear. Es cobertura posterior al freeze de PR3, no enmienda retroactiva: no hay RED contra el producto (el comportamiento ya existe, `webhook_filters.py` y `webhook.py`); la sensibilidad se prueba con un mutante temporal local (quitar el `isinstance(..., dict)`) que debe hacer fallar los tests nuevos, y se revierte sin commitear. Tests en `tests/gateway/test_webhook_filter_interpreter.py` y/o `test_webhook_session_delivery.py`: array y escalar JSON ⇒ suprimido con `reason: "script"`; objeto JSON y texto ⇒ control verde. Solo `tests/**`, un commit `test(webhook): ...` sin ids internos. Corre `scripts/check` y las suites tocadas con el entorno de pruebas; handoff con SHA nuevo. El lead lo integra en PR3 antes de INTEGRATE.
- **D-SW-22** (PR3 DOCFIX follow-up `t_4d351dec`, bloqueo 2 comentario 6660). Decide Mok, sin cambio de alcance. El tester tiene razón: las vistas derivadas solo cubrían PR2. Se añaden a `docs/specs/session-wake/requirements.md` los escenarios SW-31 / SC-31.1–31.5 (array y escalar suprimidos con `reason: "script"`; objeto y texto como control verde; sensibilidad por mutante local) y a `design_decisions.md` las entradas D-SW-21/22 (D-SW-18 aplica). Sin nuevos requisitos: el tester procede con D-SW-21.
  - PR1 → `pr/session-wake-ingress`, 4 commits: tests, la puerta de entrega (gateway), el despertador de kanban (tui) y la documentación.
  - PR2 → `pr/session-wake-cron` y PR3 → `pr/session-wake-webhook`, cada una apilada sobre la rama `pr/` de PR1, con 2–3 commits: tests, producto y documentación.
  - Los mensajes van en inglés, en Conventional Commits y sin ids internos.
