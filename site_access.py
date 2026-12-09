"""Server-side password entry for the report site. Real credentials are not code."""
from hashlib import sha256
from hmac import compare_digest
from time import monotonic

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

_SESSION = "_report_access"
_LIMIT = "_report_access_retry"
_INPUT = "_report_access_input"
_DURATION = 8 * 60 * 60


def require_access():
    try:
        secret = st.secrets["reports_access"]["password"]
    except (KeyError, StreamlitSecretNotFoundError):
        secret = None
    if not isinstance(secret, str) or not 20 <= len(secret) <= 256:
        st.title("Система отчётов")
        st.info("Доступ пока не настроен. Обратись к администратору сайта.")
        st.stop()

    expected = sha256(secret.encode("utf-8")).digest()
    now = monotonic()
    prior = st.session_state.get(_SESSION)
    if prior and now < prior[1] and compare_digest(prior[0], expected):
        return
    st.session_state.pop(_SESSION, None)

    def verify():
        entered = st.session_state.pop(_INPUT, "")
        attempts, retry_at = st.session_state.get(_LIMIT, (0, 0.0))
        time_now = monotonic()
        if time_now < retry_at:
            return
        if compare_digest(sha256(entered.encode("utf-8")).digest(), expected):
            st.session_state[_SESSION] = (expected, time_now + _DURATION)
            st.session_state.pop(_LIMIT, None)
        else:
            attempts = min(attempts + 1, 6)
            st.session_state[_LIMIT] = (attempts, time_now + min(60, 2 ** (attempts - 1)))

    st.title("Система отчётов")
    st.caption("Введите код доступа, чтобы открыть отчёты.")
    with st.form("_report_access_form"):
        st.text_input("Код доступа", type="password", max_chars=256, key=_INPUT)
        st.form_submit_button("Войти", on_click=verify)
    if _LIMIT in st.session_state:
        st.error("Неверный код. Подождите немного и попробуйте снова.")
    st.stop()
