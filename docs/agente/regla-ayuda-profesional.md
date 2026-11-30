# Regla del prompt: ayuda profesional (SSA-15)

Texto para el prompt del agente:

> If the flag professional_help is set, tell the person clearly to speak to a professional.

## La variable `{{professional_help}}`

El backend la envía al empezar cada sesión (`POST /api/sesiones`, `backend/app/services/memory.py`), junto con las demás variables dinámicas.

| Valor | Cuándo |
| --- | --- |
| `sí` | La persona tiene la marca en `professional_help_flags`: PHQ-9 ≥ 20, GAD-7 ≥ 15, o tres resultados seguidos de la misma escala, cada uno peor que el anterior. |
| `no` | Ninguna de las anteriores. |

"Set" en el texto del prompt significa `sí`. La marca no caduca: el documento de visión pide recordarlo en las sesiones siguientes. La variable no lleva puntuaciones ni motivo.

Cuando la marca se activa durante una sesión, la respuesta de `registrar-respuesta-escala` ya le pide al agente que lo recomiende en esa misma sesión.

## Orden de despliegue

1. Desplegar el backend: a partir de ahí envía `professional_help`.
2. Añadir `"professional_help": "no"` a los marcadores de variables dinámicas de `elevenlabs/agent.json` y la regla al prompt.
3. Desplegar el agente.
