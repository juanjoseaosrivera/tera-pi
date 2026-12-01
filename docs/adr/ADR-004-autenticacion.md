# ADR-004: Autenticación de usuarios

- **Estado:** Aceptado el 30 de noviembre de 2026, con los cambios de la revisión
- **Fecha:** 28 de noviembre de 2026
- **Autor:** Juanjo
- **Relacionado con:** [ADR-002](ADR-002-base-de-datos-y-modelo-de-datos.md) (tabla `users`, Argon2), [Visión y alcance](../vision-y-alcance.md) (registro con email y contraseña), [SSA-21](https://linear.app/ssapp2/issue/SSA-21), SSA-22 (implementación), SSA-24 (quitar el login de prueba)

## Contexto

Hoy el backend identifica al usuario con el login de prueba (`ALLOW_DEV_AUTH`): un email en la cabecera `X-Dev-User-Email` y un token compartido. Sirvió para el spike, pero no puede tener usuarios reales. Antes de abrir Tera-pi al grupo de pruebas (SSA-48) hace falta un login de verdad.

**Lo que condiciona la decisión:**

| Hecho | Consecuencia |
| --- | --- |
| Frontend en `https://tera-pi.pygmalion.cloud`, API en `https://api.tera-pi.pygmalion.cloud` | Son **orígenes distintos** (hace falta CORS con credenciales) pero el **mismo sitio** (`pygmalion.cloud`): las cookies `SameSite=Lax` sí viajan entre ellos |
| En la misma VPS está también el site `pygmalion.cloud` | Para el navegador, una petición desde `pygmalion.cloud` también es del mismo sitio. `SameSite` no protege de él: hace falta comprobar el `Origin` |
| Hay un solo backend, que ya tiene base de datos | No hace falta que otro servicio valide los tokens por su cuenta |
| Datos de salud (ADR-002) | Hay que poder cerrar una sesión al momento: al cerrar sesión, al cambiar la contraseña o si se pierde el móvil |
| uvicorn con 2 *workers* | Los contadores (intentos fallidos) no pueden vivir en memoria: van a la base de datos |
| La visión pide "cuenta con email y contraseña" | El acceso sin contraseña (enlace por email) queda para más adelante |

## Opciones

### A. Sesión en el servidor con cookie HttpOnly

Al iniciar sesión, el backend genera un token aleatorio, guarda **su hash** en una tabla `auth_sessions` y envía el token en una cookie `HttpOnly`. En cada petición, busca el hash en la tabla.

### B. JWT

El backend firma un token con el usuario y la caducidad. Para que JavaScript no pueda leerlo, la forma segura es un *access token* corto en memoria más un *refresh token* en una cookie `HttpOnly`, con una tabla para poder revocar el *refresh token*.

### Comparación

| Criterio | A. Cookie de sesión | B. JWT |
| --- | --- | --- |
| **XSS** (código malicioso en la página) | El token no se puede leer desde JavaScript (`HttpOnly`). El atacante puede usar la sesión mientras la página está abierta, pero no robarla | Si el JWT se guarda en `localStorage`, se puede robar y usar desde otro sitio. Con el *access token* en memoria se puede leer igualmente mientras la página está abierta |
| **CSRF** (otra web hace peticiones con tu sesión) | Riesgo, porque la cookie viaja sola. Se cubre con `SameSite=Lax`, la comprobación del `Origin` y JSON obligatorio (ver reglas) | Sin riesgo para el *access token* en una cabecera. Con el *refresh token* en cookie, el mismo riesgo y las mismas defensas |
| **Caducidad y renovación** | El servidor decide en cada petición: inactividad y caducidad absoluta | Un token corto más la renovación con el *refresh token*: dos tokens y lógica de renovación en Angular |
| **Cerrar sesión** | Se borra la fila: la sesión deja de valer al momento, en todos los *workers* | El *access token* sigue valiendo hasta que caduca, salvo con una lista de revocados, que lo convierte en una sesión en el servidor |
| **"Cerrar todas mis sesiones"** | Se borran todas las filas del usuario | Hay que revocar todos los *refresh tokens* y esperar a que caduquen los *access tokens* |
| **Código** | Una tabla, una dependencia de FastAPI y una cookie | Firma, claves, rotación de claves, dos tokens y un interceptor en Angular |
| **Ventaja propia** | Simple y revocable al momento | Que otros servicios validen el token sin consultar la base de datos. Aquí no hay otros servicios |

## Decisión

**Opción A: sesión en el servidor con una cookie HttpOnly.**

Motivos: un solo backend con base de datos, la necesidad de cerrar sesiones al momento con datos de salud, y menos código. La ventaja del JWT (validar sin consultar la base de datos) no aplica a Tera-pi.

## Reglas

### 1. La cookie

```
Set-Cookie: __Host-tera_sesion=<token>; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=2592000
```

| Atributo | Por qué |
| --- | --- |
| `__Host-` | El navegador solo la acepta con `Secure`, `Path=/` y **sin** `Domain`. Así la cookie es solo de `api.tera-pi.pygmalion.cloud`: ni `pygmalion.cloud` ni otro subdominio pueden leerla ni sobrescribirla |
| `HttpOnly` | JavaScript no la puede leer, ni siquiera con un fallo XSS |
| `Secure` | Solo viaja por HTTPS |
| `SameSite=Lax` | No se envía en peticiones de otros sitios (otras webs). `Strict` no añade nada aquí: la API no tiene páginas que se abran desde un enlace |
| Token | 32 bytes aleatorios (`secrets.token_urlsafe(32)`). En la base de datos solo se guarda su SHA-256: un volcado de la tabla no sirve para entrar |

### 2. CSRF

Tres capas, porque `SameSite` no basta: `pygmalion.cloud` es del mismo sitio.

1. **`SameSite=Lax`** frena a las webs de otros sitios.
2. **`Origin` obligatorio** en `POST`, `PUT`, `PATCH` y `DELETE` a `/api/*`: tiene que ser exactamente uno de `CORS_ORIGINS`. Si falta o no coincide, `403`. Esto frena también a `pygmalion.cloud` y a cualquier otro subdominio. Se comprueba en un *middleware* para todo `/api/*` (no ruta a ruta), así ninguna ruta nueva se queda sin la comprobación.
3. **Solo JSON.** Las peticiones que cambian datos exigen `Content-Type: application/json`. Un formulario HTML no puede enviar JSON, y `fetch` con JSON desde otro origen obliga al navegador a preguntar antes por CORS (*preflight*).

**CORS:** `allow_credentials=True` con la lista explícita de `CORS_ORIGINS`, nunca `*` (con credenciales, `*` dejaría a cualquier web leer las respuestas con la sesión de la persona). Un `Origin: null` (lo envían los `iframe` aislados y los ficheros locales) se rechaza siempre, aunque alguien lo añada a la lista por error.

Las rutas de ElevenLabs (`/tools/*` y `/webhooks/*`) no usan la cookie: siguen con su secreto compartido y su firma HMAC (ADR-001). Esta regla no les aplica.

### 3. XSS

- La cookie es `HttpOnly` (regla 1).
- Angular escapa el HTML por defecto. Está prohibido `bypassSecurityTrust*` salvo con una revisión.
- El frontend sirve una *Content Security Policy* estricta: `default-src 'self'` y `connect-src` con la API y ElevenLabs. Se detalla en Infra 04 (SSA-27).

### 4. Caducidad y renovación

| Límite | Valor | Qué pasa |
| --- | --- | --- |
| Inactividad | **14 días** sin usar la app | La sesión caduca y hay que volver a entrar. Con 7 días, quien usa Tera-pi una vez por semana se quedaría fuera justo al límite |
| Caducidad absoluta | **30 días** desde que se entró | Caduca aunque se use cada día. Es el máximo que recomienda NIST SP 800-63B-4 para AAL1 (la inactividad es opcional en AAL1) |
| Renovación | Con cada petición, como mucho una vez por hora | Se actualiza `last_seen_at`; la inactividad cuenta desde ahí |
| Acciones sensibles | Borrar la cuenta, descargar los datos, cambiar el email o la contraseña | Piden la contraseña otra vez si la última vez que se escribió fue hace más de **10 minutos** (`auth_sessions.reauth_at`, que se actualiza al entrar y al volver a escribirla) |

Al iniciar sesión se crea **siempre** un token nuevo, para que nadie pueda fijar una sesión de antemano (*session fixation*).

### 5. Cerrar sesión

- **Cerrar sesión:** se borra la fila de `auth_sessions` y se envía la cookie vacía con `Max-Age=0`.
- **Cerrar todas las sesiones:** se borran todas las filas del usuario. Se hace también, sin preguntar, al cambiar o restablecer la contraseña.
- **Borrar la cuenta** (SSA-36): las sesiones se borran en cascada con el usuario (regla 5 de ADR-002).

### 6. Contraseñas

- **Hash con Argon2id** (`argon2-cffi`, parámetros por defecto de la biblioteca), como dice ADR-002. Si los parámetros cambian, el hash se rehace en el siguiente inicio de sesión.
- **Normalización Unicode NFC** antes de calcular el hash, al registrarse y al entrar. Así "ñ" es la misma contraseña escrita desde un móvil o desde un PC, que pueden enviarla con bytes distintos. Es la forma que pide NIST SP 800-63B-4 (la versión anterior hablaba de NFKC; NFC no cambia caracteres que la persona eligió a propósito).
- **Longitud: mínimo 15 caracteres** y máximo 128, contados en caracteres Unicode (después de NFC), no en bytes: "contraseña" son 10, aunque la "ñ" ocupe 2 bytes. Sin reglas de mayúsculas, números o símbolos. Es lo que pide NIST SP 800-63B-4 cuando la contraseña es el único factor. El formulario sugiere una frase de tres o cuatro palabras ("lluvia tranquila en el puerto").
- **Contraseñas filtradas:** se rechazan las que aparecen en filtraciones públicas, con la API *Pwned Passwords* (k-anonimato: solo salen del servidor los 5 primeros caracteres del hash SHA-1, nunca la contraseña). Si la API no responde, se acepta la contraseña y se registra en el log.
- **Se rechazan** las que contienen el email, la parte del email antes de la `@` o el nombre de la persona, sin distinguir mayúsculas. Los trozos de **menos de 3 caracteres** no se buscan: un nombre como "Al" o "Jo" rechazaría muchas frases normales ("**al** final del camino").
- **Sin caducidad periódica:** solo se pide cambiarla si hay indicios de que se ha filtrado.
- **Gestores de contraseñas:** el formulario permite pegar y el autocompletado (`autocomplete="current-password"` y `"new-password"`). Bloquearlos empuja a contraseñas cortas.
- **Sin pistas ni preguntas de seguridad** ("¿nombre de tu primera mascota?"): se adivinan o se buscan en redes sociales.

### 7. Verificar el email

- Al registrarse, el backend envía un enlace con un token de un solo uso, válido **24 horas**. El enlace abre el frontend (`/verificar#token=…`, como en la regla 8).
- **Registro con un email que ya tiene cuenta:** la respuesta es la misma (`201`), para no revelar quién usa Tera-pi, pero la persona dueña del email recibe un aviso: "alguien ha intentado registrarse con tu email; si has sido tú, entra o restablece la contraseña". Así quien olvidó que tenía cuenta sabe qué hacer. Riesgo aceptado: alguien podría usarlo para enviar avisos repetidos a una dirección; lo limita el límite por IP de Nginx en `/registro` (regla 9).
- Sin verificar el email se puede entrar, pero **no se puede empezar una sesión de voz**. Así nadie trata datos de salud con un email que no es suyo.
- Se puede pedir un enlace nuevo: como mucho 3 por hora.
- **Cambiar el email:** pide la contraseña (regla 4). El email nuevo no sustituye al antiguo hasta que se verifica con su enlace. Al antiguo se le envía un aviso del cambio, sin el email nuevo completo.
- Un **restablecimiento de contraseña que termina bien** marca el email como verificado: la persona ha demostrado que lo recibe.

**Dónde se comprueba:** `POST /api/sesiones` (empezar una sesión de voz) es la barrera. Sin email verificado responde `403` y no se pide la *signed URL* a ElevenLabs.

### 8. Restablecer la contraseña

1. La persona escribe su email en "He olvidado mi contraseña".
2. La respuesta es **siempre la misma**, exista o no la cuenta: "Si hay una cuenta con ese email, te hemos enviado un enlace". Así no se puede averiguar quién usa Tera-pi.
3. El enlace lleva un token aleatorio de un solo uso, válido **30 minutos**. Se guarda solo su hash. Pedir un enlace nuevo invalida el anterior.
4. El enlace abre el frontend (`https://tera-pi.pygmalion.cloud/restablecer#token=…`). El token va después de `#`, para que no llegue a los logs de Nginx ni salga en el `Referer`. El frontend lo envía a la API en el cuerpo de un `POST`.
5. Al cambiarla: se cierran todas las sesiones (regla 5) y se envía un email avisando del cambio.
6. Límite: 3 peticiones por hora por email, y 10 por hora por IP.

### 9. Límite de intentos fallidos

El objetivo es frenar a quien prueba contraseñas sin dejar bloqueada a la persona de verdad. Por eso no hay bloqueo permanente, que permitiría a cualquiera bloquear una cuenta ajena.

| Contra | Límite | Qué pasa |
| --- | --- | --- |
| **Una cuenta** | 5 fallos seguidos | Bloqueo de **15 minutos**. Cada nuevo bloqueo dobla el tiempo, hasta un máximo de **1 hora**. Se envía un solo email de aviso por bloqueo |
| **Una cuenta** | Intentos durante un bloqueo | No cuentan: ni suben el contador ni alargan el bloqueo |
| **Una cuenta** | Un inicio de sesión correcto | `failed_login_count` y `lock_count` vuelven a 0 |
| **Una cuenta** | Un restablecimiento de contraseña que termina bien | Desbloquea la cuenta y pone los contadores a 0 |
| **Una IP** | 20 intentos por cada 10 minutos en entrar, registrarse, "he olvidado mi contraseña" y reenviar la verificación | `429 Too Many Requests`. El resto de `/api/auth/*` (por ejemplo, `/api/auth/me`, que el frontend llama al cargar) no tiene este límite |

**Por qué el tope es 1 hora y no 24:** con 24 horas, quien conozca el email de alguien podría dejarle fuera casi todo el día con 5 intentos. Con contraseñas de 15 caracteres que no aparecen en filtraciones, adivinar probando contraseñas por internet no es viable, así que un bloqueo largo apenas protege y sí permite ese abuso. El restablecimiento siempre deja entrar a la persona de verdad.

- El contador de cuenta va en la tabla `users` (`failed_login_count`, `locked_until`), porque hay 2 *workers*.
- El límite por IP va en Nginx (`limit_req`, solo en esas cuatro rutas), antes de llegar a FastAPI. Si CloudPanel no lo permite en el vhost, se hace en la base de datos.
- **Mensaje único:** "Email o contraseña incorrectos", también si la cuenta está bloqueada. El tiempo de espera se dice solo en el email de aviso.
- **Mismo tiempo de respuesta** exista o no el email: si no existe, se calcula igualmente un hash Argon2 de prueba.

### 10. Emails

Los emails de verificación, de restablecimiento y de aviso salen de un proveedor de email transaccional con servidores en la UE, con SPF, DKIM y DMARC configurados en `pygmalion.cloud`. Los emails no incluyen nunca datos de las sesiones.

**Proveedor: Scaleway Transactional Email** (región `fr-par`), elegido en SSA-22.

| | Scaleway TEM | Brevo | Lettermint |
| --- | --- | --- | --- |
| Empresa | Proveedor cloud francés | Francesa (París) | Neerlandesa, muy pequeña |
| Gratis | 300 emails al mes | 300 emails al día | 300 emails al mes |
| Después | 0,25 € por 1.000, sin cuota fija | Desde 9 $ al mes | Desde 10 € al mes |

- **Scaleway:** los emails solo pasan por sus servidores, en París, donde está también la VPS. El grupo de pruebas envía unas decenas de emails al mes: cuesta 0 €. Solo permite emails transaccionales, no marketing: en una app de salud no hay herramientas de marketing junto a los datos de las personas.
- **Brevo** (segunda opción): plan gratuito mayor y datos en la UE, pero es sobre todo una plataforma de marketing, y suspende cuentas con facilidad por sus reglas contra el abuso.
- **Lettermint:** se fundó en 2025 y tiene 2 empleados. Es mucho riesgo para el email que permite restablecer la contraseña.

**El código no depende de Scaleway.** Usa una interfaz `EmailSender` con tres implementaciones: Scaleway (su API HTTP, con `httpx`), `console` (escribe el email en el log, para desarrollo local) y una falsa para los tests. Cambiar de proveedor es una clase nueva y la variable `EMAIL_BACKEND`. En producción la API no arranca con `console`.

Los emails se envían **después de responder** (tareas en segundo plano de FastAPI). Así la petición es rápida y su tiempo de respuesta no dice si hay una cuenta con ese email. Si el envío falla, se registra en el log el id del usuario, nunca la dirección ni el enlace.

### 11. El `session_id` de la sesión de voz

`elevenlabs/README.md` deja pendiente comprobar que una sesión de voz es del usuario que la usa. Con la cookie, se reparte así:

- **Endpoints del frontend que reciben un `session_id`** (consultar, terminar o valorar una sesión): el backend comprueba que `voice_sessions.user_id` es el usuario de la cookie. Si no, `404`, igual que si no existiera, para no confirmar que existe.
- **Server tools y webhook** (los llama ElevenLabs, sin cookie): siguen identificando la sesión por el `session_id` de las variables dinámicas, con su secreto compartido y su firma (ADR-001). El navegador podría cambiar ese `session_id`, pero solo conoce los UUID de sus propias sesiones, así que solo podría afectar a sus propios datos (regla 4 de ADR-002). Es un riesgo residual aceptado.

## Cambios en la base de datos (SSA-22)

| Tabla | Cambio |
| --- | --- |
| `users` | Nuevas columnas `email_verified_at`, `password_changed_at`, `failed_login_count`, `locked_until` y `lock_count` |
| `auth_sessions` (nueva) | `id`, `user_id` (FK con borrado en cascada, **con índice**: "cerrar todas las sesiones" busca por usuario), `token_hash` (único), `created_at`, `last_seen_at`, `expires_at`, `reauth_at` |
| `auth_tokens` (nueva) | Tokens de verificación, de restablecimiento y de cambio de email: `id`, `user_id` (con índice), `kind`, `token_hash` (único), `new_email` (solo para el cambio de email), `created_at` (los límites de "3 por hora" cuentan los tokens creados en la última hora), `expires_at`, `used_at` |

**Limpieza:** una tarea diaria (temporizador de systemd en la VPS, `deploy/tera-pi-purge.timer`) borra las sesiones caducadas y los tokens caducados o usados. Los tokens de la última hora se conservan aunque estén usados, porque cuentan para el límite de 3 por hora. Así las tablas no crecen sin fin y no quedan hashes viejos que no sirven para nada.

## Fuera de alcance

- **Segundo factor (TOTP o *passkeys*).** Se valora después del grupo de pruebas. Si se añade, la longitud mínima de la contraseña puede bajar a 8 (NIST SP 800-63B-4).
- **Acceso con Google o Apple.** Añade otro tratamiento de datos y no lo pide la visión.
- **Acceso solo con un enlace por email** (sin contraseña). Es una buena opción para este público y se puede añadir sin cambiar la sesión con cookie.

## Consecuencias

**Positivas**

- Cerrar sesión es inmediato y real, en todos los *workers*.
- El token no se puede robar con JavaScript, y un volcado de la base de datos no sirve para entrar.
- El frontend no gestiona tokens: el navegador envía la cookie solo (`withCredentials: true` en Angular).

**Negativas y cómo se mitigan**

| Negativa | Mitigación |
| --- | --- |
| Una consulta a la base de datos por petición | Es por clave única (`token_hash`) y hay pocas peticiones; `last_seen_at` se escribe como mucho una vez por hora |
| Hay que defenderse de CSRF | Regla 2: `SameSite`, `Origin` y JSON obligatorio, con tests |
| 15 caracteres pueden parecer muchos | Sugerencia de una frase de palabras y un medidor en el formulario |
| Depende de un proveedor de email | Si falla, se puede entrar igualmente; solo se retrasa la verificación o el restablecimiento |

## Referencias

- [NIST SP 800-63B-4: contraseñas](https://pages.nist.gov/800-63-4/sp800-63b/authenticators)
- [NIST SP 800-63B-4: niveles de autenticación y reautenticación](https://pages.nist.gov/800-63-4/sp800-63b/aal/)
- [OWASP: Session Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)
- [OWASP: Cross-Site Request Forgery Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)
- [OWASP: Forgot Password Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html)
- [MDN: Cookie prefixes (`__Host-`)](https://developer.mozilla.org/en-US/docs/Web/HTTP/Cookies#cookie_prefixes)
- [Have I Been Pwned: Pwned Passwords (k-anonimato)](https://haveibeenpwned.com/API/v3#PwnedPasswords)
