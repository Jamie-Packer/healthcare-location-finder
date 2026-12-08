"""Load the web fonts and the small amount of CSS the theme file cannot express."""

import streamlit as st

FONTS_URL = (
    "https://fonts.googleapis.com/css2"
    "?family=Fraunces:opsz,wght@9..144,400;9..144,600"
    "&family=Inter:wght@400;500;600&display=swap"
)

CSS = f"""
<style>
@import url('{FONTS_URL}');

.stApp, .stApp p, .stApp label, .stApp li, .stApp input, .stApp textarea {{
    font-family: Inter, system-ui, -apple-system, 'Segoe UI', sans-serif;
}}
.stApp h1, .stApp h2, .stApp h3, summary {{
    font-family: Fraunces, Georgia, 'Times New Roman', serif;
    letter-spacing: -0.01em;
}}
.stApp :not(pre) > code {{ color: #e0b867; }}
.stApp pre code span {{ color: #ece6da !important; }}
.stApp h1 {{ font-weight: 600; margin-bottom: 0.25rem; }}
.stApp .block-container {{
    max-width: 1100px;
    padding-top: 3rem;
}}
@media (max-width: 640px) {{
    .stApp h1 {{ font-size: 1.9rem; }}
    .stApp .block-container {{ padding-top: 1.5rem; }}
}}
.version {{
    color: #b9b1a2;
    font-size: 0.8rem;
    letter-spacing: 0.06em;
    margin: 0.15rem 0 0.4rem 0;
}}
.lede {{
    color: #ece6da;
    font-size: 1.05rem;
    margin: 0 0 1.5rem 0;
}}

/* How to use */
.stApp [data-testid="stExpander"] details {{
    border: 1px solid #3b362e;
    border-radius: 0.75rem;
    background: #211e1a;
}}
.stApp [data-testid="stExpander"] summary {{
    font-size: 1.1rem;
    padding: 0.75rem 1rem;
}}
.stApp [data-testid="stExpander"] summary:hover {{
    color: #d4a24c;
}}

/* Result summary */
.summary {{
    border-left: 3px solid #d4a24c;
    padding: 0.15rem 0 0.15rem 0.9rem;
    margin: 1rem 0 0.75rem 0;
    font-family: Fraunces, Georgia, serif;
    font-size: 1.25rem;
}}
.summary span {{ color: #b9b1a2; font-family: Inter, system-ui, sans-serif; font-size: 0.95rem; }}

/* Wrap filter pills and align height with the Country dropdown */
.stApp [data-testid="stButtonGroup"] [role="toolbar"] {{
    flex-wrap: wrap;
    overflow: visible;
    gap: 0.45rem;
}}
.stApp [data-testid="stButtonGroup"] button {{
    min-height: 2.6rem;
    padding: 0.35rem 0.9rem;
}}

.stApp [data-testid="stDataFrame"] {{
    border: 1px solid #3b362e;
    border-radius: 0.75rem;
    overflow: hidden;
}}

/* Guide tabs */
.stApp [data-testid="stTabs"] [role="tablist"] {{
    justify-content: center;
    gap: 1.75rem;
    flex-wrap: wrap;
    border-bottom: 1px solid #3b362e;
    margin-bottom: 0.75rem;
}}
.stApp [data-testid="stTabs"] button[role="tab"],
.stApp [data-testid="stTabs"] button[role="tab"] p {{
    font-family: Inter, system-ui, sans-serif;
    font-size: 1.05rem;
    font-weight: 600;
}}
.stApp [data-testid="stTabs"] button[role="tab"] {{
    padding: 0.7rem 1.1rem;
}}
.stApp [data-testid="stTabs"] button[role="tab"][aria-selected="true"],
.stApp [data-testid="stTabs"] button[role="tab"][aria-selected="true"] p {{
    color: #e0b867;
}}

/* The main Download menu exports the full filtered scope across pages. */
[class*="st-key-locations-"] button[aria-label="Download as CSV"] {{ display: none; }}

.field-label {{
    display: flex;
    align-items: center;
    gap: 0.35rem;
    min-height: 1.5rem;
    margin: 0;
    color: #ece6da;
    font-size: 14px;
    line-height: 1.5;
}}
[data-testid="stElementContainer"]:has(.field-label) {{
    margin-bottom: -0.75rem;
}}
.field-help {{
    position: relative;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1rem;
    height: 1rem;
    border: 1px solid #b9b1a2;
    border-radius: 999px;
    color: #b9b1a2;
    font-size: 0.72rem;
    line-height: 1;
    cursor: help;
}}
.field-help-tip {{
    display: none;
    position: absolute;
    left: 0;
    top: calc(100% + 0.35rem);
    z-index: 20;
    width: 16rem;
    padding: 0.55rem 0.7rem;
    border: 1px solid #3b362e;
    border-radius: 0.5rem;
    background: #25221e;
    color: #ece6da;
    font-size: 0.85rem;
    line-height: 1.4;
}}
.field-help:hover .field-help-tip,
.field-help:focus .field-help-tip {{
    display: block;
}}
[class*="st-key-country-menu"] [data-testid="stPopoverButton"] {{
    width: 100%;
    justify-content: flex-start;
    text-align: left;
    background-color: #25221e;
    border: 1px solid #3b362e;
    border-radius: 0.5rem;
    color: #ece6da;
    font-weight: 400;
    min-height: 2.6rem;
    background-repeat: no-repeat;
    background-position: 0.7rem center;
    background-size: 1.35rem auto;
}}
[class*="st-key-country-menu"] [data-testid="stPopoverButton"]:hover {{
    border-color: #d4a24c;
    color: #ece6da;
}}
[class*="st-key-country-menu"] [data-testid="stPopoverButton"] > div {{
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
}}
[class*="st-key-country-menu"] [data-testid="stPopoverButton"] > div > div:first-child {{
    justify-content: flex-start;
    flex: 1 1 auto;
}}
[class*="st-key-country-option-"] button {{
    width: 100%;
    justify-content: flex-start;
    text-align: left;
    background-repeat: no-repeat;
    background-position: 0.7rem center;
    background-size: 1.35rem auto;
    padding-left: 2.55rem;
}}
[class*="st-key-country-option-"] button > div {{
    justify-content: flex-start;
    width: 100%;
}}
</style>
"""


def apply_theme() -> None:
    st.html(CSS)
