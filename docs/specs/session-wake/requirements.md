# Requisitos SESSION-WAKE PR2 (cron) — vista derivada

Fuente normativa: `docs/specs/2026-11-28-session-wake.md` (§3 SW-20…SW-25, §7 D-SW-16/17/18).
Este archivo solo numera escenarios para los contratos de tester; ante conflicto manda el spec.

## SW-22 (re-acotado por D-SW-16/M2)
- **SC-22.1** Retirar tests que dependen de `HERMES_SESSION_PLATFORM` en `tui`/`desktop` (incluido el parámetro `desktop-origin` del E2E).
- **SC-22.2 (control verde)**
  ```gherkin
  Dado un job con deliver "origin" y origin {platform: "local", chat_id: <session_id>}
  Cuando el scheduler entrega el resultado
  Entonces se usa deliver_to_local_chat (nota)
  Y no se invoca deliver_to_session
  ```

## SW-21 / D-SW-16 M1
- **SC-21.1 (RED)**
  ```gherkin
  Dado un job con deliver "session:<id>" y una entrega admitida
  Cuando se persiste el job store
  Entonces las claves de last_delivery_queued son exactamente {"delivery_id","status"}
  Y el texto del cuerpo no aparece en jobs.json
  ```

## D-SW-16 N3
- **SC-N3.1 (RED)**
  ```gherkin
  Dado una llamada a cronjob con deliver "session:<id>"
  Cuando se devuelve la respuesta
  Entonces el texto no contiene "Bot Chat"
  ```

# Requisitos SESSION-WAKE PR3 (webhook) — vista derivada, cobertura posterior al freeze (D-SW-21/22)

## SW-31 stdout de `script` no-objeto
- **SC-31.1** Dado una ruta con `script` cuyo stdout es JSON válido array (`[1, 2]`), cuando se ejecuta el filtro, entonces `keep=False`, `payload=None`, stdout `''`; en la ruta `deliver: session` el webhook responde `{"status":"ignored","reason":"script"}` y no despierta sesión.
- **SC-31.2** Dado stdout JSON escalar (`42`, `"just a string"`), mismo resultado que SC-31.1.
- **SC-31.3 (control verde)** Dado stdout objeto JSON (`{"z": 2, "a": 1}` multilínea), `keep=True` y el stdout literal se conserva.
- **SC-31.4 (control verde)** Dado stdout texto plano con espacios/saltos exteriores, `keep=True` y stdout con trim exterior (`padded body`).
- **SC-31.5 (sensibilidad)** Con un mutante temporal local que quite `isinstance(transformed, dict)` en `gateway/platforms/webhook_filters.py`, SC-31.1/31.2 deben fallar; el mutante no se commitea.
