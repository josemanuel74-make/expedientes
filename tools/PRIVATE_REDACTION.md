# Redacción privada de hechos

La aplicación solicita al modelo Ollama instalado en el Mac extraer fragmentos relevantes de los relatos seleccionados y después redactar su síntesis. No se usa un proveedor de IA externo. La app solo envía id del parte, fecha y relato: no manda la ficha del alumno, correo, tutores ni correcciones anteriores. Los relatos pueden contener datos personales y se tratan como tales. No se considera anónima esta información.

La primera llamada extrae fragmentos literales; la aplicación valida sus ids y verifica que existan en los relatos originales. La segunda devuelve JSON con el párrafo redactado y partes pendientes de revisión. La aplicación adjunta las fuentes originales directamente desde la selección, no citas inventadas por el modelo. Estas referencias no demuestran por sí solas que la interpretación sea correcta. El borrador exige confirmación explícita de revisión humana antes de añadirlo a Hechos y no propone sanciones. Las órdenes que pudieran aparecer en los relatos se tratan como datos, no como instrucciones. El modelo no dispone de herramientas ni acceso a archivos del centro.

Instalar con Python permanente del Mac:

```sh
python3 tools/install_private_redaction.py --identity /ruta/clave-ssh
```

Se requiere Ollama activo y el modelo local gemma4:e4b ya instalado. El instalador copia scripts a Library/Application Support/ExpedientesTeamsSync/private-redaction y crea dos LaunchAgents: es.edumelilla.expedientes-private-redaction y es.edumelilla.expedientes-private-redaction-tunnel. La pasarela escucha solo en 127.0.0.1:11437; el túnel SSH solo en 127.0.0.1:18017 del VPS. Nunca publicar estos puertos ni configurar OLLAMA_HOST=0.0.0.0.

La generación está desactivada por defecto (DISCIPLINE_REDACTION_ENABLED=false). Tras comprobar la calidad con datos reales autorizados, ejecutar el instalador con --enable y reiniciar la aplicación para aplicar la configuración. --disable la deja en comprobación manteniendo operativos los partes y el resto de la app. Sin estas opciones el instalador preserva el estado de activación.

El modelo recibe identificadores breves efímeros, no las claves reales de los partes. La pasarela remapea y valida las referencias antes de responder. Los relatos que el extractor marca como ambiguos no pasan al redactor: se señalan para concreción manual, junto con cualquier otro parte omitido por el redactor. Las expresiones en primera persona se interpretan en el contexto de un docente que redacta el parte, sin cambiar quién actúa.

La pasarela exige un token aleatorio, guardado en un archivo local con permisos 600 y en DISCIPLINE_REDACTION_TOKEN del .env del VPS. No introducir el token en Git, mensajes ni comandos con argumentos visibles. El instalador configura estas claves por la entrada estándar de SSH; preservar el resto del .env.

Los trabajos se conservan únicamente en memoria y caducan a los 15 minutos. No se registran relatos ni respuestas en los logs de la pasarela. Solo se procesa un trabajo simultáneo. La app realiza solicitudes cortas y consulta el estado de forma asíncrona: no bloquea un worker de Gunicorn durante la generación. Los enlaces de estado están firmados, caducan y quedan vinculados al administrador, alumno y versión del Excel. Cambiar de alumno o de selección descarta el resultado anterior en el navegador.

Comprobar ambos LaunchAgents, los logs private-redaction-error.log y private-redaction-tunnel-error.log, la disponibilidad de Ollama y la escucha privada del puerto en el VPS. Si el Mac duerme o se pierde la conexión, no se puede generar un borrador nuevo. La consulta del Excel y el resto de la app siguen funcionando. No se sustituye el fallo por las antiguas frases prefabricadas.

API oficial: [chat de Ollama](https://docs.ollama.com/api/chat), [salidas estructuradas](https://docs.ollama.com/capabilities/structured-outputs).
