# Plano: Google Calendar + Google Sheets

Base reutilizable (Python 3.12 + FastAPI + SQLite) para conectar un sistema propio de turnos con
**Google Calendar** (sincronización bidireccional) y **Google Sheets** (planillas y reportes).
Habla con las APIs REST de Google directamente por `httpx`, sin las librerías de Google:
menos dependencias y todo se puede probar sin internet.

## Qué resuelve

- **Autenticación de dos formas**, sin claves en el código:
  - *Cuenta de servicio*: firma un JWT RS256 con la clave del JSON y lo canjea por un token OAuth.
    El token queda en caché y se renueva un minuto antes de que venza.
  - *OAuth de usuario*: URL de consentimiento, canje del `code` por tokens y renovación con
    `refresh_token` (guardado en SQLite). Protección CSRF con `state`.
- **Calendar**: crear, editar y cancelar eventos desde la tabla local de turnos; horarios libres con
  `freeBusy` (más jornada laboral y días hábiles); sincronización **bidireccional incremental** con
  `syncToken` (si Google responde 410, sincronización completa automática); canal de
  notificaciones push (`watch`) con validación del token y renovación antes de que venza.
- **Sheets**: agregar filas (append), leer rangos (como listas u objetos), actualizar una fila por
  clave (busca la fila por id; si no existe, la agrega), crear la pestaña con encabezados si no
  existe, pestaña espejo con todos los turnos y **reporte semanal** a una pestaña.
- **API REST** para todo lo anterior (documentación interactiva en `/docs`) y **CLI** para la tarea
  programada `sincronizar`.
- **Simulador local** de Google (tokens, Calendar y Sheets) para la demo y las pruebas.
- Reintentos con espera exponencial ante 429/5xx y cuota (403 `rateLimitExceeded`), renovación del
  token ante 401, errores de Google traducidos a mensajes claros, logs útiles.

## Pedidos de Workana que cubre

- "Sincronizar los turnos de mi sistema con Google Calendar" (consultorio, peluquería, estudio).
- "Integración bidireccional entre mi app y Google Calendar: si lo muevo en el calendario, que se
  actualice en el sistema".
- "Mostrar en la web solo los horarios libres de mi agenda de Google".
- "Guardar los pedidos/formularios de mi web en una planilla de Google".
- "Actualizar el estado de un pedido en Google Sheets cuando cambia en el sistema".
- "Reporte automático semanal en Google Sheets (turnos, ventas, horas)".
- "Bot/backend que lee una planilla de Google y la usa como base de datos simple".

## Probarlo en 1 minuto (sin cuentas ni claves)

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
.venv/Scripts/python.exe demo.py
```

`demo.py` recorre el flujo completo contra el Google simulado: crea turnos que se suben a Calendar,
rechaza un horario ocupado, calcula horarios libres, simula cambios hechos a mano en Google (alta,
edición y borrado) y los baja, resuelve un conflicto, se recupera de un 410, llena la planilla espejo,
exporta el reporte semanal y actualiza una fila por clave. Usa una base temporal.

Para jugar con la API a mano (modo demo, que es el valor por defecto si no hay `.env`):

```powershell
.venv/Scripts/python.exe -m uvicorn app.main:app --port 8000
# abrir http://127.0.0.1:8000/docs
```

En modo demo aparecen endpoints `/simulador/...` para "tocar Google a mano" (crear, editar y borrar
eventos, forzar un 410, ver la planilla) y `/oauth/iniciar` usa un consentimiento simulado.

## Pruebas

```powershell
.venv/Scripts/python.exe -m pytest
```

103 pruebas, sin internet ni claves reales: transportes `httpx` falsos y el simulador. La firma del
JWT se prueba con una clave RSA generada en la propia prueba y verificada con su clave pública.
Cubren autenticación (caché, renovación, 401, errores), reintentos, Calendar (CRUD, paginado,
syncToken, 410, freeBusy, canales), la sincronización (ecos, conflictos en los dos sentidos, borrados,
410 con borrados intermedios), Sheets (append, upsert, columnas nuevas, reporte), endpoints, CLI y OAuth,
la validación del `.env` y `verificar` contra los errores reales de Google (`tests/test_primera_vez.py`).

## Instalar y configurar con Google de verdad

1. `copy .env.example .env` y poner `DEMO=false`.
2. Hacer los pasos de Google Cloud Console (abajo) y completar `GOOGLE_*`, `CALENDAR_ID` y
   `SHEETS_SPREADSHEET_ID`.
3. Verificar: `.venv/Scripts/python.exe -m app.cli verificar` (pide un token, lee el calendario y
   lista las pestañas; solo lectura; sale con código 1 si algo falla y cada falla dice "Arreglo: ...").
4. Arrancar: `.venv/Scripts/python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000`.

### Pasos en Google Cloud Console

> Los nombres de menús de Google cambian seguido: **verificarlos en la documentación vigente**
> (developers.google.com/workspace/calendar y developers.google.com/workspace/sheets) antes de
> pasárselos al cliente.

1. **Proyecto**: console.cloud.google.com > selector de proyectos > *Proyecto nuevo*.
2. **Habilitar APIs**: *APIs y servicios > Biblioteca* > habilitar **Google Calendar API** y
   **Google Sheets API**.
3. **Cuenta de servicio** (recomendado para un servidor):
   - *IAM y administración > Cuentas de servicio > Crear*. No necesita roles del proyecto.
   - En la cuenta creada: *Claves > Agregar clave > JSON*. Guardar el archivo **fuera del repo** y
     poner su ruta en `GOOGLE_CREDENCIALES_JSON`.
   - **Compartir** el calendario con el email de la cuenta (`...@...iam.gserviceaccount.com`):
     en Google Calendar > configuración del calendario > *Compartir con determinadas personas* >
     permiso *Hacer cambios en eventos*. Usar el **ID del calendario** (no `primary`) en `CALENDAR_ID`.
   - **Compartir** la planilla con el mismo email como *Editor*.
   - Nota: una cuenta de servicio no puede invitar asistentes a eventos salvo con delegación de
     dominio en Google Workspace (`GOOGLE_IMPERSONAR`).
4. **OAuth de usuario** (si el cliente prefiere autorizar con su cuenta):
   - *APIs y servicios > Pantalla de consentimiento de OAuth*: tipo *Externo* (o *Interno* en
     Workspace), nombre de la app, email de soporte, scopes de Calendar y Sheets. Mientras esté en
     modo *Prueba*, agregar el email del cliente como usuario de prueba (en modo prueba los
     refresh_token pueden vencer a los 7 días: publicar la app para producción).
   - *Credenciales > Crear credenciales > ID de cliente de OAuth > Aplicación web*, con URI de
     redireccionamiento `https://SU-DOMINIO/oauth/callback` (o `http://127.0.0.1:8000/oauth/callback`
     en local). Copiar client id y secret a `.env`.
   - Con el servidor andando, el cliente entra una vez a `/oauth/iniciar` y autoriza.
5. **Push (opcional)**: necesita una URL **https pública** (dominio propio o túnel) que llegue a
   `/webhooks/calendar`. Poner `WEBHOOK_URL` y `WEBHOOK_TOKEN`, y crear el canal con
   `POST /calendar/canales` o `python -m app.cli crear-canal`.

## Cómo funciona la sincronización

Cada pasada (`POST /sincronizar` o `python -m app.cli sincronizar`) hace, en orden:

1. **Bajar** los cambios de Google desde el último `syncToken`. Sin token (primera vez) o si Google
   responde **410**, sincronización completa. En la completa, los turnos cuyo evento ya no existe
   (y no tienen cambios locales) se marcan cancelados.
2. **Subir** los turnos locales marcados como pendientes (crear, editar con PATCH o cancelar).
3. Guardar el nuevo `syncToken`.

**Regla de conflictos**: si un turno cambió en los dos lados desde la última sincronización, **gana
el cambio más nuevo** comparando `actualizado` (hora del cambio local, UTC) con el `updated` del
evento de Google. En empate gana Google. Caso especial: borrado en Google pero editado localmente
después: gana local y el evento se vuelve a crear. (Conviene que el servidor tenga la hora sincronizada.)

**Sin bucles de eco**: lo que baja de Google se guarda como no pendiente (nunca se reenvía); al subir
se guarda el `updated` que devolvió Google, y cuando ese mismo evento vuelve en la próxima bajada con
el mismo `updated` se ignora. Además, cada evento lleva el id del turno en `extendedProperties.private`.

## Endpoints principales

| Método | Ruta | Qué hace |
|---|---|---|
| GET | `/salud` | Estado y configuración pendiente |
| GET/POST | `/turnos` | Listar (filtros `desde`, `hasta`, `estado`) / crear (verifica disponibilidad) |
| GET/PATCH/DELETE | `/turnos/{id}` | Ver / editar / cancelar (se refleja en Calendar y en la planilla) |
| GET | `/calendar/libres` | Horarios libres (`desde`, `hasta`, `duracion_min`, jornada, días) |
| POST | `/sincronizar` | Sincronización bidireccional (`?sheets=true` además vuelca la planilla) |
| POST | `/calendar/canales`, `/calendar/canales/renovar` | Canal push y su renovación |
| POST | `/webhooks/calendar` | Lo llama Google; valida el token y sincroniza en segundo plano |
| GET | `/oauth/iniciar`, `/oauth/callback` | Autorización OAuth de usuario |
| POST | `/sheets/hojas` | Crear pestaña con encabezados si no existe |
| GET | `/sheets/rango` | Leer un rango (`hoja`, `desde`, `hasta`, `como_objetos`) |
| POST | `/sheets/filas` | Append de filas (listas) o registros (objetos según encabezados) |
| PUT | `/sheets/filas/por-clave` | Actualizar filas buscando por una columna clave |
| POST | `/sheets/turnos`, `/sheets/reporte-semanal` | Espejo de turnos y reporte semanal |

Si `API_KEY` está definida, todos los endpoints de datos piden la cabecera `X-API-Key`.

## Desplegar

- **Tarea programada** (además o en lugar del push): cada 5-15 minutos
  `.venv/Scripts/python.exe -m app.cli sincronizar --sheets --renovar-canales`.
  En Windows: Programador de tareas; en Linux: `*/10 * * * * cd /ruta && .venv/bin/python -m app.cli sincronizar --sheets`.
  El reporte semanal: `python -m app.cli reporte-semanal` los lunes.
- **Servidor**: `uvicorn app.main:app --host 0.0.0.0 --port 8000` detrás de un proxy con https
  (Caddy/Nginx) en un VPS, o en Railway/Render. Montar `datos/` en un disco persistente (SQLite).
  Una sola instancia (SQLite y el lock de sincronización son locales).
- El JSON de la cuenta de servicio y el `.env` se cargan como secretos del hosting, nunca en el repo.

## Estructura

```
app/
  config.py      variables de entorno (.env)
  db.py          SQLite: turnos, estado de sync, canales, tokens OAuth
  google/        auth.py (JWT y OAuth), cliente.py (reintentos), calendar.py, sheets.py
  sync.py        sincronización bidireccional y canales push
  reportes.py    espejo de turnos y reporte semanal en Sheets
  simulador.py   Google falso (transporte httpx) para demo y pruebas
  main.py        API FastAPI          cli.py   tareas programables
demo.py          demo guiada de 1 minuto
tests/           pruebas (pytest)
```

## PRIMERA VEZ CON EL CLIENTE

1. Datos del `.env` (si un valor tiene mal formato, el programa no arranca y dice el valor exacto a poner):
   - `ZONA_HORARIA`: nombre de zona, no "UTC-3" (Argentina: `America/Argentina/Buenos_Aires`).
   - `SHEETS_SPREADSHEET_ID`: solo lo que está entre `/d/` y `/edit` en la URL de la planilla.
   - `CALENDAR_ID`: con cuenta de servicio, el ID del calendario compartido (Integrar el calendario > ID),
     nunca `primary` (sería el calendario del robot, que el cliente no ve).
2. En Google Cloud Console (con el cliente en videollamada; él hace los clics y guarda el JSON): habilitar
   **Google Calendar API** y **Google Sheets API**, crear la cuenta de servicio y su clave JSON.
3. El cliente comparte el calendario con el email de la cuenta (`...iam.gserviceaccount.com`) con
   "Hacer cambios en eventos", y la planilla como Editor.
4. `DEMO=false` y `.venv/Scripts/python.exe -m app.cli verificar`. Repetir hasta que no haya "FALLA".
   Si dice "habilitá la API", esperar 2-5 minutos después de habilitarla.
5. Prueba real corta: crear un turno de prueba desde `/docs`, verlo en el calendario del cliente, moverlo
   a mano en Google, correr `python -m app.cli sincronizar --sheets` y ver el cambio en la planilla. Borrarlo.

## CÓMO ADAPTARLO A UN CLIENTE

| # | Qué cambiar | Dónde | Tiempo |
|---|---|---|---|
| 1 | Credenciales, IDs de calendario y planilla, zona horaria | `.env` (desde `.env.example`) | 15-30 min |
| 2 | Acompañar al cliente en Google Cloud Console (proyecto, APIs, cuenta de servicio, compartir) | README, sección de pasos | 30-60 min |
| 3 | Campos del turno (ej. profesional, sala, precio) | `app/db.py` (`ESQUEMA`, `CAMPOS_TURNO`) y modelos en `app/main.py` | 30-60 min |
| 4 | Cómo se ve el evento (título, descripción, color, recordatorios, asistentes) y cómo se lee de vuelta | `app/sync.py` (`turno_a_evento`, `evento_a_campos`) | 20-40 min |
| 5 | Jornada laboral, días hábiles y duración por defecto de los turnos | parámetros de `/calendar/libres` o `calcular_libres` en `app/google/calendar.py` | 10-20 min |
| 6 | Columnas de la planilla espejo y formato del reporte | `app/reportes.py` (`ENCABEZADOS_*`, `armar_reporte_semanal`) | 20-40 min |
| 7 | Varios calendarios (uno por profesional) | `Sincronizador` por calendario en `app/servicios.py`; la clave del syncToken ya es por calendario | 1-2 h |
| 8 | Si el sistema del cliente ya tiene su base: reemplazar `Repositorio` por su tabla (mismos métodos) | `app/db.py` | 1-3 h |
| 9 | Regla de conflictos distinta (ej. "siempre gana el sistema") | `Sincronizador._aplicar_evento` en `app/sync.py` | 15-30 min |
| 10 | Push en vivo: dominio https y `WEBHOOK_URL` | `.env` + hosting | 30-60 min |
| 11 | Ajustar/agregar pruebas para los cambios | `tests/` | 30-60 min |

Total típico: **2-6 horas** según cuántos campos y calendarios haya.

## Qué preguntarle al cliente

1. ¿Dónde viven hoy los turnos/pedidos: en un sistema propio (¿cuál, qué base de datos?), en una web o solo en Google?
2. ¿Usan una cuenta de Google personal (Gmail) o Google Workspace de la empresa? ¿Quién es el dueño del calendario y de la planilla?
3. ¿Un solo calendario o uno por profesional/sala? ¿Cuántos turnos por semana, más o menos?
4. Si alguien cambia un turno en Google Calendar y otro en el sistema a la vez, ¿cuál debe ganar? (propuesta: el cambio más nuevo)
5. ¿Qué datos tiene que mostrar el evento (cliente, teléfono, servicio) y quién lo ve? ¿Hay que invitar al cliente final por email?
6. ¿Qué columnas necesita la planilla y qué reporte quiere ver (semanal, mensual, por profesional)? ¿Alguien edita la planilla a mano?
7. ¿Qué tan "en vivo" tiene que ser: alcanza con sincronizar cada 5-15 minutos o necesita aviso inmediato (push, requiere dominio https)?
8. ¿Dónde se va a alojar (VPS, Railway, su servidor) y quién paga el hosting?

## Limitaciones conocidas

- Eventos recurrentes: la serie llega como un solo evento (con `recurrence`) y las instancias
  modificadas como eventos aparte; el plano los toma como turnos sueltos y no expande la serie.
  Si el cliente usa recurrencias, sumar ese caso (1-2 h).
- El simulador imita lo necesario de Google, no todo: ante una diferencia, manda la documentación oficial.
- Hecho con ayuda de herramientas de IA y revisado con pruebas automáticas.

Licencia MIT (markbackend).
