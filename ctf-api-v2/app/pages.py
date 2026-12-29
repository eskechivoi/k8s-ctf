"""Pages the gate shows. Self-contained: they are served from the address of a challenge, where nothing else is ours."""
import base64
import html
from pathlib import Path

STATIC = Path(__file__).parent / "static"


def _font(name, file):
    data = base64.b64encode((STATIC / file).read_bytes()).decode()
    return f'@font-face{{font-family:"{name}";src:url(data:font/woff2;base64,{data}) format("woff2");font-display:swap}}'


CSS = _font("Chakra Petch", "display.woff2") + _font("Geist", "sans.woff2") + _font("Geist Mono", "mono.woff2") + """
:root{--ar-ink:#0b0910;--ar-ink2:#110d17;--ar-brand:#8a5991;--ar-deep:#4b2c52;--ar-glow:#b47cc0;--ar-lilac:#d6b4dd;--ar-fog:#ece6f0;--ar-haze:#a89cb0;--ar-line:rgba(236,230,240,.12);--ar-chamfer:18px;color-scheme:dark}
*{box-sizing:border-box;margin:0}
body{min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:24px;background:radial-gradient(60rem 36rem at 78% -8%,rgba(138,89,145,.38),transparent 68%),var(--ar-ink);color:var(--ar-fog);font:400 1.0625rem/1.6 Geist,system-ui,sans-serif}
main{width:100%;max-width:41rem;padding:1px;background:var(--ar-line);clip-path:polygon(var(--ar-chamfer) 0,100% 0,100% calc(100% - var(--ar-chamfer)),calc(100% - var(--ar-chamfer)) 100%,0 100%,0 var(--ar-chamfer))}
main>div{padding:clamp(28px,7vw,56px);background:var(--ar-ink2);clip-path:inherit}
.eyebrow{font:500 .8125rem/1.4 "Geist Mono",ui-monospace,monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--ar-lilac)}
h1{margin:14px 0 18px;font:700 clamp(2rem,8.5vw,3.5rem)/1 "Chakra Petch",system-ui,sans-serif;text-transform:uppercase;letter-spacing:-.01em}
h1 span{display:block;color:var(--ar-lilac)}
p{max-width:34em;color:var(--ar-haze)}
p+p{margin-top:10px}
a{display:inline-block;margin-top:30px;padding:13px 24px;background:var(--ar-brand);color:#fff;font:700 .9375rem/1.2 "Chakra Petch",system-ui,sans-serif;letter-spacing:.05em;text-transform:uppercase;text-decoration:none;clip-path:polygon(10px 0,100% 0,100% calc(100% - 10px),calc(100% - 10px) 100%,0 100%,0 10px)}
a:hover{background:#9a67a2}
a:focus-visible{outline:3px solid #fff;outline-offset:-6px}
.bar{height:4px;margin-top:30px;background:var(--ar-deep);overflow:hidden}
.bar i{display:block;width:38%;height:100%;background:var(--ar-glow);animation:run 1.5s ease-in-out infinite}
@keyframes run{from{transform:translateX(-100%)}to{transform:translateX(265%)}}
@media (prefers-reduced-motion:reduce){.bar i{width:100%;animation:none}}
"""

TEXTS = {
    "gone": (404, "Instancia cerrada", "Esta instancia", "ya no existe", ["Se le acabó el tiempo o alguien la paró. Es normal: cada una dura un rato.", "Vuelve al reto y arranca otra. Tendrá una dirección nueva."], None),
    "starting": (503, "Un momento", "Tu reto está", "arrancando", ["Suele tardar unos segundos. Esta página se actualiza sola en cuanto esté listo."], 2),
    "failed": (503, "Algo no va bien", "Este reto", "no arranca", ["El contenedor del reto ha fallado. No es culpa tuya.", "Vuelve al reto, para la instancia y arranca otra. Si pasa otra vez, avisa a la organización."], 15),
    "limited": (429, "Más despacio", "Demasiadas", "peticiones", ["Has superado el límite de peticiones por minuto de esta instancia.", "Espera un minuto. Si usas una herramienta automática, baja su velocidad."], None),
}


def render(ctf_url):
    """{name: (status, extra headers, HTML, plain text)}, ready to send."""
    pages = {}
    for name, (status, eyebrow, first, second, paragraphs, refresh) in TEXTS.items():
        link = '<div class="bar" role="progressbar" aria-label="Arrancando"><i></i></div>' if name == "starting" else f'<a href="{html.escape(ctf_url)}">Volver a los retos</a>'
        head = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
        body = (f'<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">{head}'
                f"<title>{first} {second}</title><style>{CSS}</style></head><body><main><div><p class=\"eyebrow\">// {eyebrow}</p><h1>{first}<span>{second}</span></h1>"
                f'{"".join(f"<p>{p}</p>" for p in paragraphs)}{link}</div></main></body></html>')
        headers = {"retry-after": str(refresh or 60)} if status in (429, 503) else {}
        pages[name] = (status, headers, body.encode(), f"{first} {second}. {' '.join(paragraphs)}\n".encode())
    return pages
