**Español** | [English](README.en.md)

# accessibility-scout

El reconocimiento previo a una auditoría de accesibilidad: un crawler que mapea un sitio y hace un inventario de sus componentes por URL. Le das una URL y recorre todas las páginas dentro del alcance de esa URL, registrando la presencia o ausencia de **66 categorías de elementos** por página en un informe `.json`.

¿Ya sabes qué páginas importan? El **modo lista** (`--only` o `--urls-file`) visita exactamente las URLs que le pasas y no descubre nada más, con las mismas 66 categorías y el mismo informe.

No es un auditor de accesibilidad. No calcula puntuaciones, conformidad WCAG ni PASS/FAIL. Hace inventario de lo que hay.

---

## Qué hace

1. Toma una URL base y la usa como **límite inferior del alcance**, no solo como origen.
2. Descubre URLs en el DOM renderizado, en `robots.txt` y en los sitemaps.
3. Vacía la cola sin límites implícitos.
4. Escribe un informe `.json` con un registro por página y un bloque de estadísticas.

### Cómo se define el alcance

El alcance es la URL base completa, comparada por segmentos de ruta. Esta es la parte importante:

| URL base | URL descubierta | ¿Dentro del alcance? |
| --- | --- | --- |
| `https://site.com/demo/mars/` | `https://site.com/demo/mars/mars2.html?a=hotels` | Sí |
| `https://site.com/demo/mars/` | `https://site.com/demo/mars2.html` | No (es hermana, no hija) |
| `https://site.com/demo/mars/` | `https://site.com/other/route` | No |
| `https://site.com/demo/mars/` | `https://other-site.com/x` | No |

La comparación es por segmentos, así que `/demo/mars` nunca captura `/demo/marsx`. **Las query strings se conservan**: `?a=hotels`, `?a=cart` y `?a=mars_map` son páginas distintas y se inventarían por separado.

> La barra final importa. Empezar en `/demo/mars/` hace que un enlace relativo `mars2.html?a=x` se resuelva como `/demo/mars/mars2.html?a=x`. Empezar en `/demo/mars` (sin barra) lo resuelve como `/demo/mars2.html`, que queda fuera del alcance. Es la resolución estándar de URLs relativas, no un caso especial.

---

## Requisitos

- **Python 3.10 o superior** (lo exige `playwright>=1.63`; verificado en 3.11 y 3.12).
- Windows, Linux o macOS.

## Instalación

```bash
git clone https://github.com/ArgTincho89/accessibility-scout.git
cd accessibility-scout
pip install -r requirements.txt
playwright install chromium
```

`playwright install chromium` descarga el navegador. Es necesario la primera vez.

---

## Uso

### El comando básico

```bash
python accessibility-scout.py "https://www.example.com/" --output "inventory.json"
```

Esa es toda la interfaz: **una URL y un archivo de salida**. El informe queda en `inventory.json`.

En Windows con el lanzador de Python:

```powershell
py -3.12 .\accessibility-scout.py "https://www.example.com/" --output ".\inventory.json"
```

### Una ejecución real (acotada, buena para una primera prueba)

```bash
python accessibility-scout.py "https://www.helbreathargentina.com/" --output "report.json" --max-pages 20
```

### Opciones

| Opción | Por defecto | Para qué sirve |
| --- | --- | --- |
| `--output` | `inventory.json` | Ruta del archivo `.json` que se escribe. |
| `--depth` | sin límite | Modo crawl: cuántos segmentos de ruta por debajo de la URL inicial se siguen. |
| `--max-pages` | sin tope | Modo crawl: tope de páginas de emergencia. |
| `--only` | desactivado | Modo lista: audita solo las URLs indicadas. Ver [Modo lista](#modo-lista-auditar-solo-las-urls-que-le-pasas). |
| `--urls-file` | ninguno | Modo lista: lee las URLs de un archivo `.txt` o `.json`. Implica `--only`. |
| `--timeout` | `30000` | Tiempo máximo de navegación en milisegundos. |

`--max-depth` se acepta como alias de `--depth`. El informe siempre muestra el valor en `stats.maxDepth`.

Sin `--max-pages` el crawler **no se detiene por su cuenta**: vacía la cola. El tope de páginas existe para sitios que generan un espacio de URLs inabarcable y en los que conviene acotar la ejecución.

---

## Controlar la profundidad: `--depth`

`--depth N` significa: seguir enlaces como máximo **N segmentos de ruta por debajo de la URL inicial**. Si se omite, se sigue cualquier enlace dentro del alcance.

Con la URL inicial `https://example.com/`:

| Comando | Páginas inventariadas |
| --- | --- |
| `--depth 0` | `https://example.com/` |
| `--depth 1` | `/` y `/1` |
| `--depth 2` | `/`, `/1`, `/1/2` |
| `--depth 4` | `/`, `/1`, `/1/2`, `/1/2/3`, `/1/2/3/4` |
| *(omitido)* | todo lo alcanzable dentro del alcance |

```bash
# Solo los dos primeros niveles
python accessibility-scout.py "https://example.com/" --depth 2 --output "shallow.json"
```

### La profundidad se cuenta desde la URL inicial, no desde la raíz del dominio

Con una URL inicial que ya tiene ruta, lo que cuenta son los segmentos por debajo de **esa** ruta:

```bash
python accessibility-scout.py "https://example.com/demo/" --depth 1
```

| Profundidad | Páginas inventariadas |
| --- | --- |
| `0` | `/demo/` |
| `1` | `/demo/`, `/demo/1` |
| `2` | `/demo/`, `/demo/1`, `/demo/1/2` |

### Cómo se refleja el límite en el informe

`--depth` poda en la frontera, no subárboles enteros. Con `--depth 2` sobre una cadena que continúa hasta `/1/2/3/4`:

| Estadística | Valor | Significado |
| --- | --- | --- |
| `pages` | 3 registros | Se inventariaron `/`, `/1` y `/1/2`. |
| `stats.discovered` | 4 | `/1/2/3` se vio y se descartó. |
| `stats.depthSuppressed` | 1 | Solo cuenta la frontera. `/1/2/3/4` nunca se descubre, porque su padre nunca se recorrió. |
| `stats.pending` | 0 | No quedó nada en cola. |
| `stats.truncated` | `true` | El límite de profundidad detuvo la ejecución. |
| `stats.complete` | `false` | Hay territorio sin explorar. |

Así que `depthSuppressed` cuenta la frontera, no todo lo que hay por debajo. Para saber cuánto queda, compara `stats.discovered` con el número de registros de `pages`.

---

## Modo lista: auditar solo las URLs que le pasas

`--only` apaga el crawler. La ejecución visita exactamente las URLs de la línea de comandos, en ese orden, y nada más: no sigue enlaces, no lee `robots.txt` ni sitemaps. Una página con quinientos enlaces produce un solo registro.

```bash
python accessibility-scout.py --only "https://www.example.com/" "https://www.example.com/en/contact" --output "audit.json"
```

`--urls-file` lee la lista de un archivo e implica `--only`. Las URLs posicionales y las del archivo se combinan, primero las posicionales. Los duplicados se reducen a su primera aparición.

```bash
python accessibility-scout.py --urls-file "urls.txt" --output "audit.json"
```

| Archivo | Formato |
| --- | --- |
| `.txt` | Una URL por línea. Se saltan las líneas vacías y las que empiezan por `#`. |
| `.json` | Un array de cadenas, o un objeto con un array `urls` (o `requestedUrls`), para poder reutilizar un informe anterior como entrada. |

Un archivo de lista mal formado detiene la ejecución con código de salida `1` y un informe mínimo, en lugar de auditar en silencio menos de lo pedido. Una sola entrada inutilizable (`mailto:`, una errata) no la detiene: se convierte en un registro `agent-check` con `Requested URL is not a valid HTTP or HTTPS URL.` y el resto de la lista se audita igualmente.

Qué cambia respecto al modo crawl:

| | Modo crawl | Modo lista |
| --- | --- | --- |
| Entrada | Una URL inicial | Cualquier número de URLs |
| Descubrimiento | Enlaces, `robots.txt`, sitemaps | **Ninguno** |
| `--depth` / `--max-pages` | Soportados | Rechazados |
| Redirecciones | Solo mismo origen y dentro del alcance | Se siguen entre orígenes (hasta 10 saltos); el registro usa la URL final |
| Navegación del lado del cliente fuera de la página | No aplica | Se aborta y se informa como `Unexpected main-frame navigation was blocked.` |
| Informe | — | Añade `requestedUrls`, la lista de referencia de lo que se pidió, en orden |

Las claves de las estadísticas son idénticas en los dos modos. En modo lista, `maxPages` y `maxDepth` son siempre `null`, `pending` y `depthSuppressed` son siempre `0`, `issues` es siempre `[]`, y `truncated` es `true` solo cuando se agotó el presupuesto de recuperación del navegador. Compara `discovered` con `processed` para ver qué URLs pedidas no se llegaron a visitar.

---

## El informe `.json`

### Estructura

```json
{
  "startUrl": "https://www.example.com/",
  "pages": [ ... ],
  "stats": { ... },
  "elementUrls": { ... }
}
```

### Una página inventariada (respuesta 2xx)

```json
{
  "url": "https://www.example.com/",
  "elements": {
    "links": true,
    "internalLinks": true,
    "externalLinks": true,
    "navigation": false,
    "headings": true,
    "h1": true,
    "forms": false
  }
}
```

`elements` contiene siempre **exactamente las 66 claves**, siempre presentes, siempre `true` o `false`. No hay puntuaciones ni niveles de severidad: es un inventario de presencia.

### Una página que no se pudo inventariar

Cuando una página no se puede inventariar, no se inventa nada. Se marca para revisión manual:

```json
{
  "url": "https://www.example.com/broken",
  "statusCode": 404,
  "action": "agent-check",
  "error": "HTTP 404"
}
```

| Campo | Significado |
| --- | --- |
| `statusCode` | Solo aparece si se recibió una respuesta HTTP. |
| `action` | Siempre `agent-check`: necesita una revisión manual o una sesión autenticada. |
| `error` | Un motivo fijo y saneado. Nunca contiene datos internos. |

El conjunto de motivos posibles es cerrado y legible: `HTTP <code>`, `off-origin redirect was blocked.`, `Redirect outside the crawl path was blocked.`, `Redirect loop was blocked.`, `Document exceeded the size limit.`, `Browser closed unexpectedly.`, `Request timed out.`, `Network request failed.`

### Estadísticas

```json
{
  "discovered": 90,
  "processed": 90,
  "failed": 6,
  "maxPages": null,
  "maxDepth": null,
  "pending": 0,
  "depthSuppressed": 0,
  "complete": false,
  "truncated": false,
  "issues": [],
  "browserLosses": 0,
  "browserRecoveries": 0,
  "maxBrowserRecoveries": 3,
  "stopReason": null,
  "teardownFailures": 0
}
```

| Clave | Significado |
| --- | --- |
| `discovered` | URLs únicas encontradas dentro del alcance. |
| `processed` | URLs que el crawler intentó inventariar. |
| `failed` | Páginas que quedaron como `agent-check`. |
| `pending` | URLs que seguían en cola al final. `0` significa que la cola se vació. |
| `complete` | `true` solo si no queda nada pendiente y nada falló. |
| `truncated` | `true` si la ejecución se cortó por un tope o por agotar el presupuesto de recuperación. |
| `stopReason` | Por qué se detuvo la ejecución, si se detuvo. `null` en un final normal. |
| `browserLosses` / `browserRecoveries` | Cuántas veces murió el navegador y cuántas se recuperó. |
| `teardownFailures` | Cierres del navegador o del contexto que fallaron. No afectan al resultado. |

**`complete: false` no siempre significa que algo se rompió.** Si alguna página devolvió 404, `complete` es `false` porque hay registros `agent-check` pendientes de revisión manual. Para saber si la exploración terminó de verdad, mira `pending` y `truncated`.

---

## `elementUrls`: encontrar un elemento sin leer todas las páginas

La última sección del informe es un índice inverso. En lugar de recorrer `pages` para responder "dónde están las imágenes", se lee una sola clave:

```json
"elementUrls": {
  "images": [
    "https://www.example.com/",
    "https://www.example.com/en"
  ],
  "h1": [
    "https://www.example.com/"
  ]
}
```

| Regla | Comportamiento |
| --- | --- |
| Solo tienen clave los elementos que fueron `true` en alguna página. | Si falta `"canvas"`, `canvas` fue false en todas las páginas inventariadas. La presencia de la clave ya es la evidencia. |
| Las páginas `agent-check` nunca aparecen. | El índice responde "dónde se vio esto", no "dónde faltaba". Una página sin inventariar no aparece bajo ninguna clave. |
| Las URLs están ordenadas, y las claves también. | Dos ejecuciones sobre las mismas páginas producen una salida idéntica byte a byte, así que los informes se comparan sin ruido. |
| No hay listas vacías. | Una clave siempre tiene al menos una URL. |

Desde un informe se va directo a la respuesta:

```python
import json

report = json.load(open("inventory.json", encoding="utf-8"))
index = report["elementUrls"]

for url in index.get("images", []):
    print("has images:", url)
```

En una ejecución real de 3 páginas, esta sección tenía 16 de las 66 claves; las otras 50 eran `false` en todas partes y por eso no aparecían, que es por lo que la sección se mantiene pequeña aunque el sitio sea grande.

---

## Las 66 categorías

**Enlaces y navegación:** `links`, `internalLinks`, `externalLinks`, `navigation`

**Imágenes y multimedia:** `media`, `images`, `picture`, `svg`, `canvas`, `video`, `audio`, `mediaSources`, `track`, `mediaTracks`

**Contenido incrustado:** `iframes`, `objects`, `embeds`, `embeddedContent`

**Encabezados:** `headings`, `h1`, `h2`, `h3`, `h4`, `h5`, `h6`

**Formularios:** `forms`, `formControls`, `inputs`, `textareas`, `selects`, `buttons`, `labels`, `fieldsets`

**Tablas:** `tables`, `tableHeaders`, `tableCaption`

**Listas:** `lists`, `orderedLists`, `unorderedLists`, `descriptionLists`, `listItems`

**Landmarks y estructura:** `landmarks`, `header`, `nav`, `main`, `footer`, `aside`, `section`, `article`

**ARIA e interactividad:** `aria`, `roles`, `interactiveElements`, `tabindex`, `dialogs`, `details`, `summary`

**Contenido:** `paragraphs`, `time`, `abbr`, `mark`

**Otros:** `languageAttributes`, `contentEditable`, `customElements`, `shadowDom`

---

## Comportamiento que conviene conocer

### Solo descubre, nunca interactúa

El crawler es **pasivo**. Extrae `a[href]`, `area[href]` y `[role="link"][href]`, y nada más.

- **No hace clic** en ningún control.
- **No envía** formularios.
- **No escribe** nada.
- **No** intenta iniciar sesión ni saltarse la autenticación.

Es deliberado. Un crawler que hace clic puede disparar acciones reales en un sitio en producción. Para una auditoría de verdad, ejecútalo en un entorno controlado.

Por eso también las páginas detrás de un login, una VPN o una sesión autenticada vuelven como `agent-check`: el crawler no puede atravesarlas por su cuenta. Gestiona la sesión desde tu agente antes de ejecutarlo.

### No es un auditor de accesibilidad

Informa de la presencia de elementos, no de la conformidad. Si necesitas una evaluación WCAG, un informe de contraste o una lista de incumplimientos, usa este informe como **entrada**: te dice dónde hay estructura y dónde no.

### Seguridad y estabilidad

- **TLS nunca se desactiva.** El crawler define `NODE_USE_SYSTEM_CA=1` solo mientras Playwright está en marcha, para que Chrome confíe en el almacén de certificados del sistema operativo (útil detrás de un proxy corporativo o con certificados internos), y después restaura el valor anterior.
- **Los errores se sanean.** Nunca se guardan call logs, cookies, cabeceras ni tokens. Los motivos del informe son cadenas fijas.
- **Los subrecursos multimedia se abortan** (vídeo y audio). No hacen falta para inventariar el DOM y son la causa habitual de agotamiento de memoria en páginas con muchos contenidos incrustados. Imágenes, scripts, estilos y fuentes se siguen cargando, así que el DOM se renderiza con normalidad.
- **Los documentos de más de 10 MB no se cargan en memoria.** Se marcan como `agent-check` en lugar de poner en riesgo el proceso.
- **Si el navegador muere, el crawler se recupera.** Lo relanza hasta 3 veces y retoma la cola donde se quedó. Lo ya inventariado nunca se pierde: el informe siempre se escribe, aunque la ejecución termine mal.

### Origen y puertos

Solo se sigue el mismo origen (mismo esquema, host y puerto efectivo). Las redirecciones a otro origen se bloquean y se registran.

---

## Estructura del proyecto

```
accessibility-scout/
├── accessibility-scout.py # punto de entrada
├── accessibility_scout/
│   ├── cli.py            # argumentos y salida JSON
│   ├── crawl.py          # modo crawl: cola, alcance, redirecciones, recuperación
│   ├── url_list.py       # modo lista: URLs explícitas, sin descubrimiento
│   ├── inventory.py      # las 66 categorías
│   └── urls.py           # normalización y comparación de alcance
├── tests/
│   ├── test_crawler.py   # modo crawl
│   └── test_url_list.py  # modo lista
├── requirements.txt
└── .gitignore
```

## Tests

```bash
python -m unittest discover -s tests
```

Los 121 tests se ejecutan contra un servidor local y nunca tocan un sitio público.

## Uso como librería

```python
from accessibility_scout import crawl_site

result = crawl_site("https://www.example.com/", max_pages=50)
for page in result["pages"]:
    if "elements" in page:
        print(page["url"], page["elements"]["h1"])
```

El modo lista es `audit_urls`:

```python
from accessibility_scout import audit_urls

result = audit_urls(["https://www.example.com/", "https://www.example.com/en"])
```

## Licencia

[MIT](LICENSE). Úsalo, modifícalo y distribúyelo comercialmente; solo conserva el aviso.
