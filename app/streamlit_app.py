"""Open the location search, with a separate help page."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st

from app.theme import apply_theme

ICON = Path(__file__).resolve().parent / "assets" / "favicon.svg"

st.set_page_config(
    page_title="Healthcare location reference",
    page_icon=ICON,
    layout="wide",
)


def _version_tuple(text: str) -> tuple[int, ...]:
    numbers = []
    for part in text.split("."):
        digits = "".join(character for character in part if character.isdigit())
        if not digits:
            break
        numbers.append(int(digits))
    return tuple(numbers)


if _version_tuple(st.__version__) < (1, 65):
    st.error(
        f"Streamlit {st.__version__} is too old for this app. "
        "It needs 1.65 or newer, from this project's virtual environment. "
        "The README run command is the one that works."
    )
    st.stop()

apply_theme()
st.session_state["navigation_ready"] = True

st.navigation(
    [
        st.Page("search.py", title="Search", default=True),
        st.Page("help.py", title="Full guide"),
    ],
    position="hidden",
).run()
