from __future__ import annotations

from html import escape



BRAND_CSS = """
<style>
:root {
  --sme-ink: #202124;
  --sme-muted: #5f6368;
  --sme-surface: #ffffff;
  --sme-subtle: #f5f6f7;
  --sme-border: #d8dade;
  --sme-accent: #335f67;
  --sme-danger: #a33434;
  --sme-radius: 12px;
}
@media (prefers-color-scheme: dark) {
  :root {
    --sme-ink: #f1f3f4;
    --sme-muted: #bdc1c6;
    --sme-surface: #171819;
    --sme-subtle: #222426;
    --sme-border: #44474a;
    --sme-accent: #8fc3ca;
    --sme-danger: #ff9b94;
  }
}
[data-testid="stSidebar"] { border-right: 1px solid var(--sme-border); }
[data-testid="stMetric"] {
  border: 1px solid var(--sme-border);
  border-radius: var(--sme-radius);
  padding: .8rem 1rem;
  background: var(--sme-surface);
}
.sme-context {
  border: 1px solid var(--sme-border);
  border-radius: var(--sme-radius);
  padding: .65rem .85rem;
  margin: 0 0 1rem;
  color: var(--sme-muted);
  background: var(--sme-subtle);
}
.sme-support {
  border-color: #b7791f;
  background: color-mix(in srgb, #b7791f 12%, var(--sme-surface));
  color: var(--sme-ink);
  font-weight: 650;
}
:is(button, input, textarea, [role="button"]):focus-visible {
  outline: 3px solid var(--sme-accent) !important;
  outline-offset: 2px;
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { scroll-behavior: auto !important; transition: none !important; animation: none !important; }
}
@media (max-width: 700px) {
  [data-testid="stMetric"] { padding: .6rem .75rem; }
}
</style>
"""


def apply_brand_styles(st_module) -> None:
    st_module.markdown(BRAND_CSS, unsafe_allow_html=True)


def context_banner(st_module, company_name: str, role: str, *, support_access: bool = False) -> None:
    css_class = "sme-context sme-support" if support_access else "sme-context"
    prefix = "Audited support mode · Read-only company settings · " if support_access else ""
    st_module.markdown(
        f'<div class="{css_class}">{prefix}Workspace: {escape(company_name)} · Role: {escape(role)}</div>',
        unsafe_allow_html=True,
    )


def mascot_svg(size: int = 56) -> str:
    """Mascot display is temporarily disabled."""
    return ""
