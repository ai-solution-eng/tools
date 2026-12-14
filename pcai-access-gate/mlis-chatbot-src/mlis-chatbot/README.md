# MLIS Chatbot — PCAI framework tile

A Streamlit chat UI for any model served on HPE MLIS (KServe / vLLM / NIM). MLIS exposes an
OpenAI-compatible API behind a bearer token, so the app uses the standard OpenAI client:
model picker from `/v1/models`, streaming responses, system prompt, temperature and max tokens.

```
mlis-chatbot/
├── app/                      Streamlit app (app.py, requirements.txt)
├── Dockerfile                python:3.11-slim, non-root UID 1000, port 8501
├── build-and-push.sh         build amd64 image → push axc11/mlis-chatbot → helm lint + package
└── helm/mlis-chatbot/        PCAI-compliant chart (AIE 1.11 framework layout)
    ├── values.yaml           mlis.*, chat.*, ezua.* sections
    └── templates/
        ├── _hpe-ezua.tpl     hpe-ezua/app, /type=vendor-service, /component
        ├── deployment.yaml   labels on pod template, probes on /_stcore/health
        ├── service.yaml
        ├── secret.yaml       MLIS token (skipped if mlis.existingSecret is set)
        └── ezua/
            ├── virtualService.yaml   tile endpoint via istio-system/ezaf-gateway
            └── authpolicy.yaml       oauth2-proxy SSO
```

## 1. Build and push the image

```bash
./build-and-push.sh 0.2.0        # docker login as axc11, buildx --platform linux/amd64 --push
```

Produces `docker.io/axc11/mlis-chatbot:0.2.0` (+ `latest`) and `dist/mlis-chatbot-0.2.0.tgz`.
Air-gapped cluster: mirror the image to Harbor and set `image.repository` to
`${AIRGAP_REGISTRY}/axc11/mlis-chatbot`.

## 2. Get the MLIS endpoint and token

In AI Essentials → Tools & Frameworks → MLIS, open your deployment and copy its endpoint URL;
generate an API token for it. The app accepts the URL with or without the trailing `/v1`.

## 3. Import into AI Essentials

Tools & Frameworks → **Import Framework** → upload `dist/mlis-chatbot-0.2.0.tgz`, then edit the
values in the wizard:

```yaml
mlis:
  endpoint: "https://<deployment>.<project>.${DOMAIN_NAME}/v1"
  model: ""            # blank = first model from /v1/models
  apiKey: "<token>"    # or existingSecret: <secret-name>
  verifySSL: true
ezua:
  virtualService:
    endpoint: "mlis-chatbot.${DOMAIN_NAME}"
```

If `mlis.endpoint` is left empty, users enter the endpoint and token in the app sidebar instead.

## TLS to the MLIS endpoint

If the platform uses a private CA, either mount it:

```yaml
caBundle:
  enabled: true
  configMapName: <configmap-with-root-ca>
  key: ca.crt
```

or, for a demo only, set `mlis.verifySSL: false`.

## Optional: seamless SSO redirect

Keycloak Admin → realm **UA** → Clients → UA → Settings → add redirect URL
`https://mlis-chatbot.<DOMAIN_NAME>/oauth2/callback`.

## Run locally

```bash
pip install -r app/requirements.txt
MLIS_ENDPOINT=https://... MLIS_API_KEY=... streamlit run app/app.py
```

## Troubleshooting

| Symptom | Check |
|---|---|
| Tile health **Unknown** | Pods must carry `hpe-ezua/app=<release>` and `hpe-ezua/type=vendor-service`: `kubectl get pods -n <ns> --show-labels` |
| **Open** button inactive / wrong URL | `ezua.virtualService` in EzAppConfig values; EzApp controller logs in `ezapp-system` |
| Page loads but spins forever | Websocket blocked — the VirtualService sets `timeout: 0s`; Streamlit runs with CORS/XSRF off for the proxy chain |
| `Could not list models` / SSL error | Endpoint URL, token, and CA bundle / `verifySSL` |
