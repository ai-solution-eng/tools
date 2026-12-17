# pcai-app-import — reference

Supporting detail for `SKILL.md` beside this file: the EzAppConfig CR skeleton and field rules.

## EzAppConfig CR skeleton

Build in the workspace as `ezappconfig-<chart-name>.yaml`:

```yaml
apiVersion: ezconfig.hpe.ezaf.com/v1alpha1
kind: EzAppConfig
metadata:
  labels:
    hpe-ezua/imported-app: "true"
  name: <chart-name>-<chart-version>-<epoch-ms>
spec:
  backoffLimit: 3
  category: <from step 3>
  chartVersion: <from Chart.yaml>
  description: <from step 3>
  install: true
  label: <from step 3>
  logoImage: <base64 of the icon PNG>
  name: <exact chart name from Chart.yaml>
  options:
    create-namespace: "true"
    namespace: <from step 3>
    timeout: 45m
    wait: "true"
  values: |-
    <contents of the edited values-override.yaml, indented to sit inside this block scalar>
  version: ""
```

## Field rules

- `metadata.name` — `<chart name>-<chart version>-<epoch milliseconds>`, e.g. `arize-phoenix-4.0.17-1769614071004`. Milliseconds: `date +%s000` or `python3 -c 'import time; print(int(time.time()*1000))'`.
- `logoImage` — `base64 -i logo.png | tr -d '\n'` (macOS) or `base64 -w0 logo.png` (GNU). Strip every newline; embedded line breaks corrupt the logo.
- `name` — the exact chart name from `Chart.yaml`, not the label and not the directory name when those differ.
- Fixed fields, do not change: `backoffLimit: 3`, `install: true`, `options.create-namespace`, `options.timeout`, `options.wait`, `version: ""`.
- `category` — exactly one of `dataScience`, `dataEngineering`, `analytics`.
- **No cluster-populated fields.** If you are looking at a captured live CR (one with `creationTimestamp`, `uid`, `resourceVersion`, `generation`, or `finalizers`), leave those out — the cluster adds them on import.
- The `values` block scalar is the classic indentation trap: every line of `values-override.yaml` must be indented consistently under `values: |-`, with the file's own relative indentation preserved. Build the file and then verify with `scripts/verify_ezappconfig.py` rather than trusting your eyes.
- Server-side validation (`apply_ezappconfig` / the `/manifest` endpoint): single YAML document, `kind: EzAppConfig`, allowlisted `apiVersion`, DNS-1123 `metadata.name`, no `metadata.namespace`, `spec.name` and `spec.chartVersion` required, target-namespace policy (`kube-system` / `kube-public` / `kube-node-lease` always denied). A `400` states the reason — fix the CR, do not retry unchanged.
