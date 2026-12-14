"""
MLIS Chatbot — a minimal Streamlit chat UI for models served by HPE MLIS (KServe / vLLM / NIM).

MLIS exposes an OpenAI-compatible API (`/v1/chat/completions`, `/v1/models`) behind a bearer
token, so this app talks to it with the standard OpenAI client.

Configuration (env vars, all overridable in the sidebar):
  MLIS_ENDPOINT      Base URL of the deployment, e.g. https://llama.my-project.pcai.example.com/v1
  MLIS_API_KEY       Bearer token generated for the MLIS deployment
  MLIS_MODEL         Model name as served (blank = auto-pick first from /v1/models)
  SYSTEM_PROMPT      Default system prompt
  TEMPERATURE        Default temperature (float)
  MAX_TOKENS         Default max tokens (int)
  MLIS_VERIFY_SSL    "true" (default) / "false"
  MLIS_CA_BUNDLE     Path to a CA bundle (e.g. the PCAI root CA) used to verify the endpoint
  APP_TITLE          Page title
  SSO_SHOW_USER      "true" (default) — show the signed-in user from PCAI SSO headers
  SSO_DEBUG_HEADERS  "false" (default) — show the request headers the app receives (secrets masked)
"""

import os
import sys

import httpx
import streamlit as st
from openai import OpenAI

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sso  # noqa: E402


def env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


APP_TITLE = os.getenv("APP_TITLE", "MLIS Chatbot")
DEFAULTS = {
    "endpoint": os.getenv("MLIS_ENDPOINT", ""),
    "api_key": os.getenv("MLIS_API_KEY", ""),
    "model": os.getenv("MLIS_MODEL", ""),
    "system_prompt": os.getenv("SYSTEM_PROMPT", "You are a helpful assistant."),
    "temperature": float(os.getenv("TEMPERATURE", "0.7")),
    "max_tokens": int(os.getenv("MAX_TOKENS", "1024")),
    "verify_ssl": env_bool("MLIS_VERIFY_SSL", True),
    "ca_bundle": os.getenv("MLIS_CA_BUNDLE", ""),
}
SSO_SHOW_USER = env_bool("SSO_SHOW_USER", True)
SSO_DEBUG_HEADERS = env_bool("SSO_DEBUG_HEADERS", False)

st.set_page_config(page_title=APP_TITLE, page_icon="💬", layout="centered")


def normalise_endpoint(url: str) -> str:
    """Accept either the bare deployment URL or one ending in /v1."""
    url = url.strip().rstrip("/")
    if url and not url.endswith("/v1"):
        url += "/v1"
    return url


@st.cache_resource(show_spinner=False)
def get_client(endpoint: str, api_key: str, verify_ssl: bool, ca_bundle: str) -> OpenAI:
    verify: bool | str = verify_ssl
    if verify_ssl and ca_bundle and os.path.exists(ca_bundle):
        verify = ca_bundle
    return OpenAI(
        base_url=normalise_endpoint(endpoint),
        api_key=api_key or "none",
        http_client=httpx.Client(verify=verify, timeout=httpx.Timeout(300.0, connect=10.0)),
    )


@st.cache_data(ttl=60, show_spinner=False)
def list_models(endpoint: str, api_key: str, verify_ssl: bool, ca_bundle: str) -> list[str]:
    client = get_client(endpoint, api_key, verify_ssl, ca_bundle)
    return [m.id for m in client.models.list().data]


# ---------------------------------------------------------------- identity (PCAI SSO)
try:
    request_headers = dict(st.context.headers)
except Exception:  # noqa: BLE001 — no request context (e.g. bare-mode tests)
    request_headers = {}
user = sso.get_user(request_headers)

# ---------------------------------------------------------------- sidebar
with st.sidebar:
    if SSO_SHOW_USER:
        if user:
            label = user["name"] or user["username"]
            st.markdown(f"👤 **{label}**")
            if user["email"] and user["email"] != label:
                st.caption(user["email"])
        else:
            st.caption("👤 Not signed in via SSO")
    if SSO_DEBUG_HEADERS:
        with st.expander("SSO debug: request headers"):
            st.caption(f"Identity found from: {user['source'] if user else '—'}")
            st.json(sso.redacted(request_headers))
            if user and user["groups"]:
                st.caption("Groups: " + ", ".join(map(str, user["groups"])))
    st.divider()

    st.header("Connection")
    endpoint = st.text_input("MLIS endpoint", value=DEFAULTS["endpoint"],
                             placeholder="https://<deployment>.<project>.<domain>/v1")
    api_key = st.text_input("API token", value=DEFAULTS["api_key"], type="password")
    verify_ssl = st.toggle("Verify TLS certificate", value=DEFAULTS["verify_ssl"])

    model = DEFAULTS["model"]
    models: list[str] = []
    if endpoint:
        try:
            models = list_models(endpoint, api_key, verify_ssl, DEFAULTS["ca_bundle"])
            st.success(f"Connected · {len(models)} model(s)")
        except Exception as e:  # noqa: BLE001 — surface any connection error to the user
            st.error(f"Could not list models: {e}")
    if models:
        idx = models.index(model) if model in models else 0
        model = st.selectbox("Model", models, index=idx)
    else:
        model = st.text_input("Model", value=model)

    st.header("Generation")
    system_prompt = st.text_area("System prompt", value=DEFAULTS["system_prompt"], height=100)
    temperature = st.slider("Temperature", 0.0, 2.0, DEFAULTS["temperature"], 0.05)
    max_tokens = st.number_input("Max tokens", 16, 32768, DEFAULTS["max_tokens"], 64)

    if st.button("Clear chat", use_container_width=True):
        st.session_state.messages = []
        st.rerun()

# ---------------------------------------------------------------- chat
st.title(f"💬 {APP_TITLE}")
st.caption(f"Model: `{model or '—'}`")

if "messages" not in st.session_state:
    st.session_state.messages = []

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

if prompt := st.chat_input("Ask something…", disabled=not (endpoint and model)):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    payload = ([{"role": "system", "content": system_prompt}] if system_prompt else []) \
        + st.session_state.messages

    with st.chat_message("assistant"):
        try:
            client = get_client(endpoint, api_key, verify_ssl, DEFAULTS["ca_bundle"])
            stream = client.chat.completions.create(
                model=model,
                messages=payload,
                temperature=temperature,
                max_tokens=int(max_tokens),
                stream=True,
            )

            def tokens():
                for chunk in stream:
                    if chunk.choices and chunk.choices[0].delta.content:
                        yield chunk.choices[0].delta.content

            answer = st.write_stream(tokens())
            st.session_state.messages.append({"role": "assistant", "content": answer})
        except Exception as e:  # noqa: BLE001
            st.error(f"Request failed: {e}")

if not endpoint:
    st.info("Set the MLIS endpoint and token in the sidebar (or via MLIS_ENDPOINT / MLIS_API_KEY).")
