# Futuro Perfecto Design System

Sistema de diseño (solo oscuro) basado en los documentos *Futuro Perfecto · viaja de 1998 a 2026*. Es el único DS del dashboard.

## Uso (drop-in)

```html
<link rel="stylesheet" href="./src/design-system/css/tokens.css">
<link rel="stylesheet" href="./src/design-system/css/components.css">
<link rel="stylesheet" href="./src/design-system/css/app-components.css">
<link rel="stylesheet" href="./src/design-system/css/futuro-perfecto.css">
```

Las fuentes se importan desde `tokens.css`. `tokens.css` define las variables (`--bg`, `--surface`, `--accent`, `--sp-*`, `--radius-*`, `--sev-*`…), por lo que `components.css` y `dashboard.css` se re-tematizan sin renombrar nada.

## Eras

`<body data-era="0|1|2|3">` (sin atributo = era 3).

| Era | Año | Nombre | Acento |
|---|---|---|---|
| 0 | 1998 | Pasado analógico | `#3dff7a` |
| 1 | 2008 | Circuitos temporales | `#ffb020` |
| 2 | 2018 | Ignición | `#ff6a13` |
| 3 | 2026 | Futuro perfecto | `#3df2ff` |

Para animar entre eras, interpola con `p ∈ [0,1]` (ver `preview.html`): establece las variables por JS y `--p` para pista, anillo y barras; añade `.shift` al contenedor al cruzar de era.

## Componentes nuevos

`.chip`, `.pn`, `.btn` (+`-primary/-secondary/-ghost`), `.track` (`-line/-fill/-mark`), `.ring`, `.bar`, `.step`, `.led` (`r/a/g`), `.log`, `.toast`, `.code-legacy/.code-modern`, `.h-ignite`, `.badge-*`.

## Contenido

| Ruta | Qué es |
|---|---|
| `tokens/tokens.json` | Fuente única de tokens y definición de eras |
| `css/tokens.css` | Variables `:root` + `[data-era]` |
| `css/components.css`, `css/app-components.css` | Layout y componentes de aplicación (re-tematizados con tokens/`color-mix`) |
| `assets/` | Logo shift88 |
| `css/futuro-perfecto.css` | Efectos de era y componentes |
| `preview.html` | Demo interactiva (slider de progreso) |

Accesibilidad: respeta `prefers-reduced-motion`; `:focus-visible` con acento de la era.
