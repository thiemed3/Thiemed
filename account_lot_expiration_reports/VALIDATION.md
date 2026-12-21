# Validación: importes y monedas por lote en factura Odoo 19

Fecha: 2026-12-14. Rama: `fix/thiemed-invoice-lot-amounts-currency-v19`.

## Contrato estándar revisado

Se revisaron en la imagen `thiemed-odoo:19.0-local` (Odoo
`19.0-20260926`) los archivos:

- `account/views/report_invoice.xml`: cantidad, precio, descuento, columnas
  condicionales y subtotal de la línea.
- `l10n_cl/views/report_invoice.xml`: prepara `line_amounts` con
  `_l10n_cl_get_line_amounts()`, usa `price_item_document`,
  `price_line_document`, `total_discount` y `main_currency`; añade
  `td_discount_currency` después del porcentaje de descuento.
- `l10n_cl/models/account_move_line.py`: las facturas nacionales usan la base
  contable en moneda de compañía (`balance`); las de exportación usan
  `price_subtotal` en moneda de documento. El unitario se deriva de esa base
  considerando el descuento. El método también alimenta el DTE.

La suma del reparto toma el subtotal localizado original, redondeado exactamente
como se muestra en la moneda correspondiente. No se obtiene multiplicando
unitarios ya redondeados por las cantidades. El helper recibe los mismos
`line_amounts` que la plantilla y no modifica ese diccionario.

El override compartido preexistente del módulo calcula `total_discount` con el
precio bruto en moneda de factura, incluso cuando el subtotal localizado está
en moneda de compañía. El helper corrige **solamente el descuento presentado**:
usa la base neta localizada y el porcentaje, siguiendo la fórmula estándar CL.
Para descuento del 100%, conserva el unitario anterior al descuento y usa
`invoice_currency_rate` si es necesario. No se cambió el método compartido ni
el circuito tributario para resolver un problema del PDF.

## Entorno aislado y preparación

- PostgreSQL desechable: contenedor `thiemed-test-db`, base `thiemed_test`.
- Repositorio montado solo lectura en `/mnt/thiemed-addons`.
- Enterprise montado solo lectura desde
  `/home/natu/odoo-lab/incrementa-v19/src/enterprise`.
- Evidencia local: `/tmp/opencode/invoice-lots/`.
- Se instalaron `l10n_cl_edi_account_accountant`, `mrp` y `base_automation`.
  Se cargó el plan `cl` con moneda CLP, se activó EUR y se normalizaron las
  listas de precios iniciales a CLP para las pruebas existentes de guías.
- Se desactivaron crons y servidores de correo; modo SII `SIIDEMO`.
  Los tests existentes bloquean explícitamente emisión/envío DTE mediante mocks
  y usan un diario no electrónico. El sondeo PDF también bloqueó la emisión
  DTE del flujo de entrega y utilizó un diario no electrónico.
- La vista preexistente `kill_studio_cedible_footer` exige un ancla de Studio
  ausente en una base vacía. Se reprodujo esa ancla como una vista heredada
  **solo en la base desechable** antes de instalar el módulo. Se cargaron todos
  los archivos originales del addon, incluido `report_invoice_hide.xml`.
  No se utilizó una copia del módulo con archivos omitidos.
- En las últimas ejecuciones se conservó el `data_dir` del entorno aislado y se
  configuraron sus adjuntos en BD. No se utilizó la base permanente del lab.

Comando final ejecutado (los valores de conexión son exclusivos del contenedor
desechable):

```bash
docker run --rm --network container:thiemed-test-db \
  -e HOST=127.0.0.1 -e USER=odoo -e PASSWORD=odoo \
  -v /home/natu/odoo-lab/thiemed-v19/repos/Thiemed:/mnt/thiemed-addons:ro \
  -v /home/natu/odoo-lab/incrementa-v19/src/enterprise:/mnt/enterprise-addons:ro \
  -v /tmp/opencode/invoice-lots:/mnt/evidence \
  thiemed-odoo:19.0-local odoo -d thiemed_test \
  -u account_lot_expiration_reports --test-enable \
  --test-tags=/account_lot_expiration_reports \
  --max-cron-threads=0 --stop-after-init \
  --addons-path=/usr/lib/python3/dist-packages/odoo/addons,/mnt/enterprise-addons,/mnt/thiemed-addons \
  --db_host=127.0.0.1 --db_user=odoo --db_password=odoo \
  --data-dir=/mnt/evidence/data --logfile=/mnt/evidence/suite-3.log
```

## Resultados ejecutados

| Ejecución | Resultado real |
| --- | --- |
| Compilación Python y parseo XML iniciales | Correctos; no validan por sí solos la herencia QWeb. |
| Instalación inicial | Detectó un XPath de subtotal inexistente en Odoo 19; corregido usando `td_subtotal`. |
| Instalación siguiente | Cargó `report_invoice.xml`; bloqueada por el ancla Studio preexistente ausente. Resuelto preparando la base aislada. |
| `suite-1.log` | 65 tests: 2 fallos y 2 errores; detalle debajo. |
| `suite-2.log` | 65 tests: 0 fallos, 0 errores. |
| `suite-3.log` (final, con casos adicionales) | **67 tests: 0 fallos, 0 errores**, 86,32 s. Incluye las suites existentes de guías. |
| PDF real con wkhtmltopdf | 3 documentos generados; texto y conservación de importes verificados. |
| `git diff --check` | Correcto. |

Los nueve tests nuevos cubren reparto desigual, precio unitario, descuentos,
redondeo residual positivo/negativo, importe pequeño, lote con cantidad cero,
nacional USD frente a exportación USD con centavos, nacional EUR/UF, IVA incluido,
cantidad negativa/cero, asignación desconocida, descuento 100%, devolución real,
nota de crédito y reimpresión histórica sin escritura. También se ampliaron las
aserciones del test de kit para comprobar que conserva importes solo en la
primera fila. Las aserciones QWeb verifican las celdas de cada lote y su formato
monetario, además de los valores Python. Se comprueba que los valores compartidos
que alimentan el DTE permanecen iguales después del reporte.

### Errores intermedios y correcciones

- La prueba nueva USD no fijaba la moneda de la factura: el diario sintético
  la dejaba en CLP. Se fijó explícitamente la moneda del fixture.
- La reimpresión de una factura sintética posteada con secuencia no electrónica
  fallaba al convertir `LTSY/2026/00001` a entero en el encabezado CL. Se asignó
  un número sintético numérico antes del posteo, manteniendo el diario no
  electrónico.
- Una prueba existente de guía heredaba una lista USD sin tasa, y otra no
  encontraba EUR porque estaba inactiva. Se corrigió la preparación de la base
  desechable; no se modificó código de guías para solventarlo.
- La primera corrida registró lecturas de filestore ausente por usar contenedores
  efímeros sin conservar `data_dir`. Las siguientes usaron el directorio aislado
  persistente y adjuntos en BD; la ejecución final no registra ese error.
- El primer sondeo PDF buscaba el nombre de lote sin contemplar el salto de
  línea del PDF (`PDF-LOT-` + `A`). Se normalizó el texto extraído antes de
  comprobarlo. No fue un fallo de importes ni de conversión PDF.

## Evidencia PDF

Sondeo local `pdf_probe.py`, resultado `pdf-results.json` y logs
`pdf-probe-2.log` / `pdf-server.log`. Se usó un servidor HTTP desechable para
servir CSS/fuentes a wkhtmltopdf; el log registra respuestas HTTP 200 para ambos
bundles de reporte. Se usó `report_pdf_no_attachment=True`; los fixtures del
sondeo se revirtieron con rollback.

| Archivo | Moneda presentada | Unitario | Subtotales de lotes | Descuentos de lotes | Tamaño |
| --- | --- | ---: | --- | --- | ---: |
| `national-clp.pdf` | CLP | 100 | 90 + 360 | 10 + 40 | 24.800 bytes |
| `national-usd.pdf` | CLP | 10.000 | 9.000 + 36.000 | 1.000 + 4.000 | 25.009 bytes |
| `export-usd.pdf` | USD | 10,01 | 9,01 + 36,04 | 1,00 + 4,01 | 25.678 bytes |

Cada archivo tiene dos páginas (copias del reporte). Se verificaron `%PDF`,
extracción de los dos lotes y subtotales, conservación de `cantidad_lote`,
`write_date`, subtotal/total contable y valores compartidos de localización.

## Alcance y limitaciones

- Validación con datos sintéticos aislados, no con una muestra de facturas de
  Producción. Los PDFs no certifican la diagramación de todas las personalizaciones
  Studio de Thiemed; el ancla de cedible fue sintética.
- No se firmó ni envió XML tributario y no se hizo una comparación de DTE firmado.
  Se verificó la inmutabilidad de sus valores compartidos y se dejó intacto el
  código que lo genera.
- La instalación en una base completamente vacía sigue necesitando el ancla
  Studio preexistente: esta tarea no modifica `report_invoice_hide.xml`.
- Se mantienen los avisos de configuración por `/mnt/extra-addons` inexistente
  en los contenedores de prueba; las rutas efectivas del código sí se cargaron.
- El submódulo `soportetierranube/payroll_cl` ya tenía un cambio local al inicio.
  No fue editado ni incluido en staging. No se creó commit, merge ni despliegue.
- Los logs y PDF son evidencia temporal local, no archivos versionados del addon.
