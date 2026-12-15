# Línea de leads — WhatsApp de Daniel 3334-0477 (v32.5)

Si un cliente le escribe al **3334-0477** y Daniel no le contesta desde su app
en **5 minutos**, el bot lo atiende por ese mismo número:

- Da precios de lo que hay en Zoho, igual que el 88402536.
- En **consumibles MIG, plasma y TIG** no da precio. Pregunta marca y modelo de
  la máquina y de la antorcha, amperaje, número de parte o foto, cantidad y
  ciudad.
- Avisa a Daniel (por el 88402536 al 9704-1381) cuando entra a un chat.
- Cuando el cliente deja de escribir (8 min), le manda a Daniel un **resumen**
  con lo que hace falta para cotizar o para pedirle la cotización al proveedor.
- En cuanto Daniel escribe en ese chat desde su app, el bot **se retira** de
  esa conversación por 12 horas.
- Los 6 números autorizados que le escriban al 3334-0477 no se tratan como
  leads: el bot no les contesta.

## Lo que hay que hacer en Meta (una sola vez)

1. El 3334-0477 tiene que estar en la app **WhatsApp Business** (no WhatsApp
   normal), actualizada.
2. En Meta (WhatsApp Manager / Embedded Signup del mismo app que usa el bot),
   agregar el número eligiendo la opción de **conectar una cuenta existente de
   WhatsApp Business app (coexistencia)**. Así Daniel sigue usando su app y la
   API recibe los mensajes al mismo tiempo. Meta pide escanear un QR desde la
   app.
3. En la configuración del webhook del app (la misma URL `/webhook` del bot),
   suscribir los campos **`messages`** y **`smb_message_echoes`**. Sin
   `smb_message_echoes` el bot no se entera de que Daniel contestó desde su app
   y entraría a todos los chats a los 5 minutos.
4. Asegurarse de que el token del bot (`WA_ACCESS_TOKEN`) tenga acceso al nuevo
   número. Si es de otra cuenta de WhatsApp Business, poner su token en
   `WA_LEADS_ACCESS_TOKEN`.
5. En Render, poner el **Phone number ID** del 3334-0477 en
   `WA_LEADS_PHONE_NUMBER_ID` y reiniciar. Mientras esté vacío, la línea de
   leads está apagada.

## Variables (Render)

| Variable | Default | Qué hace |
|---|---|---|
| `WA_LEADS_PHONE_NUMBER_ID` | vacío | Phone number ID del 3334-0477. Vacío = apagado |
| `WA_LEADS_ACCESS_TOKEN` | = `WA_ACCESS_TOKEN` | Token, solo si es otro |
| `LEADS_WAIT_MIN` | 5 | Minutos que espera a que Daniel conteste |
| `LEADS_HUMAN_HOLD_HOURS` | 12 | Horas que el bot no entra a un chat donde Daniel escribió |
| `LEADS_SUMMARY_IDLE_MIN` | 8 | Minutos de silencio del cliente antes del resumen |
| `LEADS_NOTIFY_PHONE` | 50497041381 | A quién le llegan avisos y resúmenes |

## Limitaciones

- Los avisos a Daniel salen por el 88402536. WhatsApp solo los entrega si
  Daniel le escribió al bot en las últimas 24 h.
- Los temporizadores viven en memoria: si Render reinicia el servicio durante
  la espera de 5 minutos, ese lead no se atiende solo.
- Un cliente que escribe a las dos líneas comparte el mismo historial; las
  respuestas salen por la última línea por la que escribió.
