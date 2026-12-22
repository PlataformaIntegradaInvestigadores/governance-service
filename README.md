# Centinela — governance-service

Servicio FastAPI del Componente E de Centinela: gobernanza de la salida generada
por otros servicios. Evalúa cada respuesta contra una política versionada,
registra la decisión y, si la política lo pide, retiene la respuesta para que un
administrador la revise antes de entregarla.

Este README es para quien desarrolla o integra el servicio. Explica qué hace,
cómo ejecutarlo y dónde está el detalle. Los contratos HTTP y las decisiones de
arquitectura están en inglés, en [`docs/contracts/`](docs/contracts/) y
[`docs/adr/`](docs/adr/).

## Estado

El servicio es un prototipo desplegado en staging, detrás de `gateway-service`.
Funciona hoy:

- Q&A gobernada: proxy de `search-service/generate-qa` con evaluación,
  retención y entrega diferida.
- Recomendaciones gobernadas: proxy de `ethical-recommender-service` que
  evalúa la configuración de equidad aplicada.
- Casos de revisión protegidos, con resolución final y vencimiento.
- Autenticación de administradores mediante `X-Admin-Token`.
- Muestreo retrospectivo reproducible de entregas de Q&A.

Pendiente: políticas institucionales aprobadas. El almacén PostgreSQL con cadena de hashes cubre Q&A, revisión,
recomendaciones, RAG y explicaciones. Las políticas incluidas (`policies/*.yaml` y su gemelo JSON) son borradores experimentales, no
umbrales institucionales.

## Inicio rápido

Requisito: Python 3.11, el objetivo de despliegue y de CI. Las versiones
resueltas están fijadas en `constraints.txt`.

1. Crea el entorno e instala las dependencias:

   ```powershell
   py -3.11 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
   ```

2. Copia `.env.example` a `.env`. La configuración por defecto no necesita
   base de datos ni servicios externos.
3. Inicia la API:

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8005
   ```

4. Confirma que responde en `GET /health`, `GET /api/v1/status` y `/docs`.

`/health` describe solo el proceso de la API: un servicio sano no implica que
los controles de gobernanza estén configurados. El puerto 8005 es provisional
hasta acordarlo con el mantenedor.

## Configuración

Las variables usan el prefijo `GOVERNANCE_` y se leen también de `.env`. Una
configuración inválida falla al crear la aplicación. Los archivos de ejemplo no
contienen credenciales.

| Variable | Uso | Valor por defecto |
|---|---|---|
| `ENVIRONMENT` | `local`, `staging` o `production` | `local` |
| `PUBLIC_BASE_PATH` | Servidor declarado en OpenAPI | `/api/v1` |
| `PORT` | Puerto en Compose y contenedor (Uvicorn directo usa `--port`) | `8005` |
| `DATABASE` | Archivo SQLite escribible; requerido por revisión, Q&A, recomendaciones y RAG | sin valor |
| `DATABASE_URL` | PostgreSQL (URL libpq) en lugar de `DATABASE`; no admite ambos | sin valor |
| `AUDIT_CHECKPOINT_PATH` | Archivo de puntos de control de la cadena de auditoría | sin valor |
| `CONTENT_KEYS` | Claves de cifrado del contenido protegido (`id:base64,...`); requerido con `DATABASE_URL` | sin valor |
| `CONTENT_RETENTION_DAYS` | Días que se conserva el contenido protegido en PostgreSQL | `30` |
| `ADMIN_VERIFIER_BASE_URL` | Origen interno de `search-service` que valida tokens | sin valor |
| `ADMIN_VERIFIER_TIMEOUT_SECONDS` | Tiempo máximo de validación (máx. 30) | `3` |
| `REVIEW_WINDOW_MINUTES` | Plazo para resolver un caso (máx. 10080) | `1440` |
| `QA_UPSTREAM_BASE_URL` | Origen de `search-service`; activa la Q&A gobernada | sin valor |
| `QA_RELEASE_KEY` | Secreto aleatorio estable, ≥ 32 caracteres, igual en todas las instancias | sin valor |
| `QA_POLICY_PATH` | Política de Q&A | `policies/search-qa-review.draft-1.yaml` |
| `QA_SAMPLING_POLICY_PATH` | Política del muestreo retrospectivo | `policies/qa-retrospective-sampling.v1.yaml` |
| `QA_TIMEOUT_SECONDS` | Tiempos de fase de httpx (máx. 120) | `30` |
| `QA_RETAIN_SYNTHETIC_DELIVERIES` | Solo local: conserva cuerpos sintéticos para el muestreo | `false` |
| `RECOMMENDER_UPSTREAM_BASE_URL` | Origen de `ethical-recommender-service` | sin valor |
| `RECOMMENDER_HMAC_KEY` | Clave HMAC externa, ≥ 32 caracteres | sin valor |
| `RECOMMENDER_POLICY_PATH` | Política de equidad | `policies/recommender-fairness.draft-3.yaml` |
| `RECOMMENDER_MONITOR_POLICY_PATH` | Política del monitor por ventanas | sin valor |
| `RECOMMENDER_TIMEOUT_SECONDS` | Tiempo máximo hacia el recomendador (máx. 120) | `30` |
| `RAG_UPSTREAM_BASE_URL` | Origen de `rag-service`, sin ruta; activa el RAG gobernado | sin valor |
| `RAG_RELEASE_KEY` | Secreto aleatorio estable, ≥ 32 caracteres, para los tokens de revisión RAG | sin valor |
| `RAG_POLICY_PATH` | Política de RAG | `policies/rag-ask-review.draft-1.yaml` |
| `RAG_TIMEOUT_SECONDS` | Tiempo máximo hacia `rag-service` (máx. 120) | `60` |

Las políticas vigentes están en YAML (`policies/*.yaml`, con sus hashes en
`policies/SHA256SUMS.txt`). Los cargadores aceptan también el JSON equivalente,
que se conserva junto a cada YAML con los mismos valores. Un documento YAML
debe ser un único mapa con claves de texto únicas y valores directos, sin
anclas ni etiquetas; las versiones numéricas van entre comillas (`'1'`).
Cambiar el formato conserva la política validada y la instantánea guardada;
cambiar un valor exige una versión nueva.

Guarda las bases locales en el directorio ignorado `local/` y usa solo datos
sintéticos.

## API

Todas las rutas cuelgan de `/api/v1`. Las de administrador exigen la cabecera
`X-Admin-Token`.

| Método y ruta | Quién | Propósito |
|---|---|---|
| `POST /governed/qa/generate` | Solicitante | Generar Q&A gobernada |
| `GET /governed/qa/reviews/{review_id}` | Solicitante (token de revisión) | Consultar una Q&A retenida |
| `POST /governed/recommender/recommend` | Solicitante | Obtener recomendaciones gobernadas |
| `GET /governed/recommender/reviews/{review_id}` | Solicitante (token de revisión) | Consultar una recomendación retenida |
| `POST /governed/rag/ask` | Solicitante | Preguntar al RAG con gobernanza |
| `GET /governed/rag/reviews/{review_id}` | Solicitante (token de revisión) | Consultar una respuesta RAG retenida |
| `GET /supervisors/me` | Administrador | Comprobar el token (`{"role": "admin"}`) |
| `GET /review-cases/` | Administrador | Listar casos por estado y tipo, sin contenido |
| `GET /review-cases/{case_id}` | Administrador | Ver un caso retenido |
| `GET /assessments/{assessment_id}/explanation` | Administrador | Explicar una decisión registrada |
| `POST /review-cases/{case_id}/resolution` | Administrador | Aprobar, modificar o rechazar un caso |
| `POST /qa-samples/` | Administrador | Crear una muestra retrospectiva |
| `GET /qa-samples/{sample_id}` | Administrador | Leer una muestra |
| `GET /qa-samples/{sample_id}/deliveries/{assessment_id}` | Administrador | Leer una entrega muestreada |
| `PUT /qa-samples/{sample_id}/deliveries/{assessment_id}/resolution` | Administrador | Confirmar, marcar o corregir una entrega |
| `GET /qa-samples/{sample_id}/interventions` | Administrador | Tasas de intervención |
| `GET /status` | Cualquiera | Metadatos del servicio |

Los contratos completos:

- [Q&A gobernada](docs/contracts/search-generate-qa.v1.md)
- [Recomendaciones gobernadas](docs/contracts/ethical-recommender-recommend.v1.md)
- [RAG gobernado](docs/contracts/rag-ask.v1.md)
- [Muestreo retrospectivo](docs/contracts/qa-samples-v1.md)
- [Explicación de decisiones](docs/contracts/decision-explanation.v1.md)

Para activar el monitor en el prototipo local, configure
`GOVERNANCE_RECOMMENDER_MONITOR_POLICY_PATH` con la ruta de una política
versionada. El archivo `policies/recommender-monitor.draft-1.yaml` contiene
valores provisionales para la referencia y los umbrales. El monitor conserva
conteos, métricas y transiciones en SQLite y usa la revisión asíncrona existente.

## Flujo de gobernanza

```mermaid
sequenceDiagram
    actor S as Solicitante
    participant P as PEP
    participant D as PDP
    participant U as Servicio gobernado
    participant A as Almacén
    participant H as Revisión (HITL)
    actor R as Administrador
    S->>P: Petición
    P->>U: Petición reenviada
    U-->>P: Salida
    P->>D: Salida y política
    D-->>P: Veredicto
    P->>A: Decisión, evento y, si se retiene, caso (una transacción)
    alt Permitir
        P-->>S: 200 con la salida
    else Denegar, o fallo al evaluar o guardar
        P-->>S: 403
    else Retener
        P-->>S: 202 con review_id y review_token
        R->>H: Abre y resuelve el caso
        H->>A: Resolución y evento
        S->>P: Consulta con review_token
        P->>A: Lee el caso y su resolución
        P-->>S: 200, 202 o 403
    end
```

1. El solicitante llama a una ruta gobernada. El servicio reenvía la petición
   al servicio de origen.
2. El evaluador aplica la política versionada: Q&A devuelve `allow`, `suspend`
   o `deny`; recomendaciones, `permit`, `retain` o `deny`.
3. La decisión, la instantánea de la política y, si hay retención, el caso de
   revisión se guardan en una sola transacción.
4. Según el veredicto:
   - Permitido: 200 con la respuesta.
   - Retenido: 202 con `review_id` y `review_token`.
   - Denegado, o fallo del origen, de la política o del almacenamiento: 403.
5. El solicitante consulta la revisión con el token como credencial Bearer:
   202 mientras está pendiente, 200 tras aprobar o modificar, 403 si se
   rechaza, vence o la credencial no es válida.

El servicio falla de forma cerrada: ante cualquier error deniega o retiene,
nunca libera. No interpretes el éxito por el código HTTP del origen:
`search-service` puede devolver errores dentro de un 200.

Mantén el token de revisión fuera de logs y URL, y usa TLS en el borde público.

### Q&A

La política borrador retiene toda respuesta no vacía dentro del número esperado
de pares, incluso la completa: los identificadores de fuente no verifican el
contexto real ni el respaldo de cada afirmación. Deniega cuerpos malformados,
errores de generación y conteos inutilizables. Una versión de política con
`allow_complete: true` permite entregar directamente la respuesta completa.
Detalle en [ADR 0004](docs/adr/0004-governed-qa-policy-enforcement.md).

### Recomendaciones

El servicio evalúa los parámetros de `rerank` realmente aplicados, no los
pedidos. La política borrador retiene las respuestas que desactivan la
equidad. Las respuestas protegidas omiten nombres y los autores se
seudonimizan con HMAC. Detalle en
[ADR 0006](docs/adr/0006-governed-recommendations.md).

### RAG

La política borrador retiene toda respuesta estructuralmente completa. Las
citas `[n]` se resuelven por posición en los bloques; una cita sin bloque
retiene la respuesta con `RAG_CITATION_WITHOUT_BLOCK` y una respuesta sin citas,
con `RAG_CITATIONS_MISSING`. El servicio reconstruye el informe de referencias,
no reenvía el detalle de errores del origen y rechaza `stream: true` con 422.
El texto completo de los fragmentos queda en el expediente protegido para el
revisor. Sin `RAG_UPSTREAM_BASE_URL`, ambas rutas responden 403. Detalle en
[ADR 0009](docs/adr/0009-rag-ask-governance.md).

## Revisión por administradores

Cada petición protegida envía el token a
`GET /internal/auth/validate-admin-token/` en `search-service`. Solo un 204
autoriza. Ver [ADR 0005](docs/adr/0005-supervision-through-admin-token.md).

| Situación | Estado | `code` |
|---|---|---|
| Falta la cabecera | 401 | `AUTHENTICATION_REQUIRED` |
| Token inválido o rechazado | 403 | `ADMIN_TOKEN_REJECTED` |
| Verificador inaccesible, lento o con respuesta inesperada | 503 | `ADMIN_VERIFIER_UNAVAILABLE` |
| Falta el verificador o la base de datos | 503 | `SUPERVISION_NOT_CONFIGURED` |

Listado (`GET /review-cases/`): los parámetros son `status` (`pending` por
defecto, `expired`, `approve`, `modify` o `reject`), `case_type` (`qa`,
`recommendation` o `rag`), `limit` (de 1 a 100, por defecto 25) y `cursor`.
Responde `{"items": [...], "next_cursor": ...}`, ordenado por vencimiento. Cada
elemento trae `case_id`, `case_type`, `created_at`, `expires_at`, `status`,
`policy` y `reason_codes`. No incluye pares, listas, bloques, justificaciones
ni supervisores. Un caso pendiente cuyo plazo pasó aparece como `expired`, igual
que en la vista. Un parámetro o un cursor inválido recibe 422
`INVALID_REQUEST`. Ver [ADR 0011](docs/adr/0011-review-case-list.md).

Reglas de resolución (`approve`, `modify` o `reject`):

- Rechazar o modificar exige una justificación (máx. 2000 caracteres). Aprobar
  también la exige si la salida tiene `PARTIAL_GENERATION`,
  `SOURCE_EVIDENCE_INCOMPLETE`, `RAG_CITATION_WITHOUT_BLOCK` o
  `RAG_CITATIONS_MISSING`. En RAG, `modify` lleva `answer_text` y sus citas
  deben resolverse contra los bloques originales (si no, 422
  `INVALID_RAG_CORRECTION`).
- En Q&A y RAG se admiten `rubric_labels`: códigos de la rúbrica por par o
  párrafo. Son opcionales, no sugieren un resultado ni reemplazan la
  justificación. Si no corresponden al caso, 422 `INVALID_RUBRIC_LABELS`. Ver
  [ADR 0014](docs/adr/0014-review-context-and-rubric-labels.md).
- Un caso tiene una sola resolución final. Otro resultado u otro supervisor
  recibe 409 `CASE_ALREADY_RESOLVED`.
- El caso vence tras `REVIEW_WINDOW_MINUTES`. Una resolución tardía registra el
  vencimiento y recibe 409 `CASE_EXPIRED`; la salida vencida nunca se libera.
  Los casos que nadie intenta resolver quedan registrados como vencidos con
  `python -m app.cli expire-reviews` (ver
  [Vencimiento de casos](#vencimiento-de-casos)).
- Otros errores: 404 `CASE_NOT_FOUND`, 422 `JUSTIFICATION_REQUIRED` o
  `INVALID_REQUEST`. Los cuerpos de error solo traen `code` y `trace_id`.
- Si el contenido guardado de un caso ya no coincide con su digest (por
  ejemplo, un texto cifrado alterado), el servicio responde 500
  `INTEGRITY_CHECK_FAILED` y no libera nada. Ver
  [ADR 0013](docs/adr/0013-audited-records-checked-against-their-events.md).
- Las vistas usan `Cache-Control: no-store` y la creación responde 201 (200 si
  se repite la misma petición).

Ver [ADR 0003](docs/adr/0003-final-review-resolutions-with-expiry.md).

### Explicación de una decisión

`GET /assessments/{assessment_id}/explanation` devuelve al administrador el
expediente de una decisión registrada: veredicto original, códigos de razón,
política con sus parámetros, parámetros aplicados cuando se registraron y la
evidencia del caso protegido mientras se conserve. Usa la decisión original,
aunque después se resuelva la revisión o cambie la versión de la política.
Detalle en el [contrato de explicación](docs/contracts/decision-explanation.v1.md).
Funciona con SQLite (`DATABASE`) y con PostgreSQL (`DATABASE_URL`). Si la
retención ya borró el contenido del caso, la explicación sale sin evidencia.

## Datos y auditoría local

- El caso de revisión de Q&A guarda los pares pregunta-respuesta, los
  identificadores de fuente, la consulta y el texto enviado de esas fuentes.
  Ese texto viene del solicitante y no se contrasta con el corpus. Descarta la
  salida cruda y los demás campos del origen y de la petición.
- En RAG, el caso guarda la consulta, la respuesta, los bloques con su texto y
  los tiempos. La instantánea de la política RAG lleva el discriminador
  `kind: rag`; las de Q&A y recomendaciones conservan sus bytes.
- Las decisiones y los casos son de solo anexado. Un digest SHA-256 detecta
  contenido alterado al leer (`ReviewCaseIntegrityError`).
- El contenido protegido no aparece en logs, mensajes de excepción, `repr` ni
  consultas generales. Solo `SqliteReviewCaseRepository` lo lee.
- Una política no cambia dentro de su versión: reutilizar ID y versión con otro
  contenido lanza `PolicyVersionConflictError`.

Límites del prototipo: SQLite no cifra en reposo, y quien pueda abrir el
archivo puede leer o reemplazar registros, o desactivar triggers y checksums.
No es una cadena de hashes, un log anclado ni una base de producción. No se
auditan las vistas y ningún comando registra los vencimientos en SQLite
(`expire-reviews` solo trabaja con PostgreSQL). Ver
[ADR 0001](docs/adr/0001-protected-review-cases-in-local-store.md).

## Almacén PostgreSQL

Con `GOVERNANCE_DATABASE_URL` en lugar de `GOVERNANCE_DATABASE` el servicio usa
PostgreSQL 16 o superior. Configurar ambos falla. Q&A, revisión,
recomendaciones, RAG y explicaciones mantienen los mismos puertos y el mismo
comportamiento HTTP; un fallo de almacenamiento deniega la salida. La migración
`0003` añade la evidencia del recomendador y las observaciones del monitor de
equidad, ambas de solo anexado y encadenadas en `audit_events`. La `0004` añade
las etiquetas de la rúbrica a las resoluciones. Ver
[ADR 0012](docs/adr/0012-recommender-and-rag-on-postgresql.md).

1. Crea los roles con `centinela-ops/production/governance/`. El rol de
   ejecución solo tiene `SELECT` e `INSERT`.
2. Aplica las migraciones con el rol migrador:
   `GOVERNANCE_DATABASE_URL=<URL del migrador> python -m app.cli migrate`.
3. Arranca el servicio con el rol de ejecución. Se niega a arrancar si faltan
   migraciones o si el rol puede actualizar, borrar o truncar una tabla.

Cada escritura añade en la misma transacción un evento a `audit_events` con
`hash = sha256(prev_hash || cuerpo JSON canónico)`. Los eventos llevan metadatos,
el `trace_id` de la petición y digests SHA-256 del contenido retenido, nunca el
contenido. Los triggers rechazan `UPDATE`, `DELETE` y `TRUNCATE` incluso al dueño
de la tabla.

Con el rol de auditoría de solo lectura y `GOVERNANCE_AUDIT_CHECKPOINT_PATH`:

- `python -m app.cli verify-audit` recalcula la cadena e informa la primera
  secuencia rota (código de salida 1). Después compara cada registro de las
  tablas de dominio con el evento que lo creó: un registro editado, un registro
  sin evento o un evento sin registro también salen con código 1.
- `python -m app.cli checkpoint-audit` guarda la cabeza de una cadena válida en
  un archivo JSON lines. Guárdalo donde el servicio no pueda escribir: es la
  referencia que revela una cadena reescrita o truncada.

Límites: un superusuario aún puede desactivar los triggers; la cadena lo hace
visible solo hasta el último punto de control. Un registro de dominio editado
se detecta al verificar, no al leerlo. El rol de ejecución puede añadir eventos
bien formados: la cadena prueba que el historial no cambió, no que cada evento
sea legítimo. Ver
[ADR 0008](docs/adr/0008-postgresql-audit-store-with-hash-chain.md) y
[ADR 0013](docs/adr/0013-audited-records-checked-against-their-events.md).

### Vencimiento de casos

`python -m app.cli expire-reviews`, con el rol de ejecución, registra cada caso
de Q&A, RAG o recomendaciones que venció sin resolución: guarda la resolución
`expired` y su evento `review.resolved`. Escribe `{"expired": <n>}`.

- Usa `GOVERNANCE_REVIEW_WINDOW_MINUTES`; debe tener el mismo valor que en el
  servicio.
- No toca los casos en plazo ni los resueltos. Repetirlo no crea eventos nuevos,
  y si se interrumpe, la siguiente ejecución registra los que falten.
- Solo lee metadatos: no necesita `GOVERNANCE_CONTENT_KEYS` y también registra
  casos cuyo contenido ya purgó la retención.
- En el evento, `expires_at` es el momento en que venció el caso y `resolved_at`
  el momento en que se registró.

El servicio no lo ejecuta por su cuenta. Lo programa
`centinela-ops/production/governance/run_scheduled_jobs.sh`, antes de
`purge-expired` y `checkpoint-audit`. Entre dos ejecuciones, un caso vencido
sigue bloqueado aunque su evento todavía no exista. Ver
[ADR 0003](docs/adr/0003-final-review-resolutions-with-expiry.md).

### Contenido cifrado y retención

PostgreSQL guarda el contenido retenido (casos de revisión, justificaciones,
contenido modificado, entregas retenidas y decisiones de muestra) solo en
`protected_content`, cifrado con AES-256-GCM. Los registros auditados guardan
únicamente el SHA-256.

- `GOVERNANCE_CONTENT_KEYS`: `id:base64key[,id:base64key...]` con claves de 32
  bytes, tomadas de los secretos del despliegue. Es obligatoria con
  `GOVERNANCE_DATABASE_URL`. La primera clave cifra y todas las listadas
  descifran, así que una clave rotada sigue en la lista hasta que vence su
  contenido.
- `GOVERNANCE_CONTENT_RETENTION_DAYS` (30 por defecto) debe superar el plazo de
  revisión.
- `python -m app.cli purge-expired`, con el rol de ejecución, borra el contenido
  vencido y registra un evento `protected_content.purged` por fila. La consulta
  de un caso purgado se deniega (403); las demás rutas responden 410
  `CONTENT_EXPIRED`.

El rol de ejecución solo puede borrar filas vencidas de `protected_content`; un
trigger hace cumplir el plazo. Perder las claves deja ilegible el contenido, no
los registros de auditoría. El prototipo SQLite guarda el contenido en claro. Ver
[ADR 0010](docs/adr/0010-encrypted-protected-content-with-retention.md).

## Uso sin HTTP

El flujo también funciona como biblioteca, útil para experimentos offline:

```python
from pathlib import Path

from app.main import create_qa_assessor

Path("local").mkdir(exist_ok=True)
assessor = create_qa_assessor(
    Path("policies/search-qa-review.draft-1.yaml"),
    Path("local/assessments.sqlite3"),
)
record = assessor.execute({"status": "error", "qa_pairs": []})
assert record.assessment.verdict == "deny"
```

Para evaluar sin guardar, usa
`app.infrastructure.qa_response.assess_qa_response(response, policy)`. Esa
función no libera contenido ni crea auditoría.

## Arquitectura

```mermaid
flowchart TB
    Front["centinela-front"] --> GW["gateway-service"]
    GW -->|"solicitante: rutas gobernadas"| PEP
    GW -->|"administrador: X-Admin-Token"| HITL
    GW -->|"administrador: X-Admin-Token"| XAI

    subgraph Governance["governance-service"]
        PEP["Punto de aplicación (PEP)"]
        HITL["Revisión humana (HITL)"]
        XAI["Explicabilidad"]
        PEP -->|"pide la versión"| POL["Almacén de políticas"]
        PEP -->|"evalúa la salida"| PDP["Punto de decisión (PDP)"]
        PEP -->|"solo recomendaciones"| MON["Monitor de equidad"]
        PEP -->|"abre y consulta casos"| HITL
        PEP --> AUD["Registro de auditoría"]
        MON --> AUD
        HITL --> AUD
    end

    PEP -->|"reenvía la petición"| UP["Servicios gobernados:<br/>search-service, rag-service,<br/>ethical-recommender-service"]
    AUD --> DB[("PostgreSQL")]
    XAI --> DB
    CLI["Tarea programada:<br/>checkpoint-audit"] --> DB
    CLI --> CP["Punto de control externo"]
```

Cada flecha va de quien llama a quien responde. El token de administrador se
valida en `search-service`. En local, SQLite puede ocupar el lugar de
PostgreSQL. Las rutas no gobernadas van del gateway a cada servicio y no
aparecen.

Capas con la regla de dependencia hacia adentro:

- `app/domain`: modelos inmutables y protocolos de repositorio, sin frameworks.
- `app/application`: casos de uso; no importa Pydantic, HTTP ni SQLite.
- `app/infrastructure`: carga estricta de políticas JSON, clientes httpx hacia
  los orígenes y repositorios SQLite.
- `app/api`: rutas FastAPI; `app.api.errors` traduce errores de dominio a
  respuestas con código.
- `app/main.py`: raíz de composición.

`tests/test_architecture.py` verifica la regla de dependencia. OpenAPI declara
como servidor `GOVERNANCE_PUBLIC_BASE_PATH`. El gateway publica el servicio en
`/api/governance` y reescribe a `/api/v1`; además dirige aquí las rutas públicas
de Q&A, recomendaciones y RAG (ver el README de `gateway-service`).

## Calidad

Ejecuta antes de cada commit:

```powershell
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m black --check .
.\.venv\Scripts\python.exe -m pytest --cov=app --cov-report=term-missing --cov-report=xml --junitxml=report.xml
```

La cobertura de ramas debe ser ≥ 90 %. Las reglas de código, pruebas,
seguridad y revisión están en los
[estándares de ingeniería](docs/engineering-standards.md). La CI usa
Python 3.11, valida Compose y construye la imagen Docker; no despliega.

Las pruebas de PostgreSQL llevan la marca `integration` y se ejecutan cuando
`GOVERNANCE_TEST_POSTGRES_URL` apunta a un rol que puede crear roles y esquemas
(la CI levanta uno). Sin esa variable se omiten.

## Contenedor

Crea la red externa si no existe y levanta el servicio:

```powershell
docker network create centinela-net
docker compose up -d --build
```

Compose publica solo en loopback, ejecuta como usuario no root, elimina
capacidades y monta el sistema de archivos en solo lectura.

Compose pasa al contenedor todo el `.env` del directorio (Compose 2.24 o
posterior). Sin ese archivo el servicio arranca, pero Q&A, RAG, recomendaciones
y revisión responden 403 o 503 porque no tienen almacén ni servicios. En staging:

1. Crea `/opt/centinela/governance-service/.env` en el servidor, fuera de Git,
   con `GOVERNANCE_ENVIRONMENT=staging`, `GOVERNANCE_DATABASE_URL` (rol de
   ejecución), `GOVERNANCE_CONTENT_KEYS`, `GOVERNANCE_ADMIN_VERIFIER_BASE_URL` y,
   por caso, su origen y su clave: `QA_UPSTREAM_BASE_URL` y `QA_RELEASE_KEY`,
   `RAG_UPSTREAM_BASE_URL` y `RAG_RELEASE_KEY`, `RECOMMENDER_UPSTREAM_BASE_URL` y
   `RECOMMENDER_HMAC_KEY`. Usa los nombres de red de `centinela-net`.
2. Antes de cada despliegue que traiga una migración, aplícala con el rol
   migrador (sección PostgreSQL). El servicio no arranca con migraciones
   pendientes y el despliegue revierte al commit anterior.
3. Tras desplegar, `GET /api/v1/status` debe responder `true` en cada caso de
   `cases` (`qa`, `rag`, `recommender` y `review`). El campo dice qué rutas
   están configuradas, sin orígenes ni claves; no prueba que el servicio de IA
   responda.

El sistema de archivos es de solo lectura: en contenedor usa `DATABASE_URL`, no
`DATABASE`. Restringe el `.env` del servidor al usuario que despliega (`chmod 600`).

## Trazabilidad

Work items de Azure Boards:

- AB#221–224: PBI, arranque, workflows y contenedor.
- AB#230/231: evaluación de políticas y pruebas.
- AB#240/241: casos de revisión protegidos; en PostgreSQL se cifran y se
  purgan al vencer la retención (AB#321, ADR 0010).
- AB#242, AB#244/245: vista, resolución y vencimiento de casos.
- AB#248: verificación del token de administrador.
- AB#258/259/260: almacén PostgreSQL, roles, cadena de hashes y su
  verificación (ADR 0008).
- AB#217/218/236/237: base parcial; la tarea YAML sigue abierta.

## Publicación

Sincroniza antes de empezar y sube las ramas `feature/*` cuando pasen las
comprobaciones. Abrir PR, fusionar y desplegar requieren aprobación del
responsable: fusionar en `develop` despliega en staging automáticamente. Ver la
sección 9 de los [estándares de ingeniería](docs/engineering-standards.md).
