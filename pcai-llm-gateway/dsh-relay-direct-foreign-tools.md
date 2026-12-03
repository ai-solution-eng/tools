# dsh-relay-direct-foreign-tools.patch — apply notes

## What it changes

The harness prompt says, on every PTC step:

> `run_code` is the only tool you can call directly — a tool call naming any other tool fails.

That is true for the harness's own registry and FALSE on a route that fronts the model with the PCAI
gateway relay: the gateway injects `pcai_tools`, `pcai__retrieve` and (after a `describe`) real
`<server>__<tool>` definitions into the SAME request. Measured 2026-12-01: a model that believed the
sentence wrapped `prometheus__prom_query` inside a program and got
`TypeError: tools.prometheus__prom_query is not a function`, then looped.

The patch adds an opt-in `directForeignTools` flag to `@deepseek-ai/dsh-tool-registry-ptc`:

* default `false` → the existing instruction, byte for byte (every snapshot and non-relay deployment
  is unchanged);
* `true` → the relay-aware rule instead:

> `run_code` is the program entry for the tools the SDK below declares — call those from inside a
> program, never directly. This model route also executes tools the harness does not bind
> (gateway-relayed tools): those are called directly at top level, never from inside a program.

Files: `packages/core/tool-registry-ptc/src/config.ts`, `.../src/index.ts`, `.../tests/ptc.spec.ts`
(2 new tests), `.../tests/run-code.spec.ts` (Config-defaults assertion).

Verified in a writable reflink copy of the checkout: `vitest run packages/core/tool-registry-ptc` →
**240 passed**, `oxlint` → 0 warnings, `tsc -p tsconfig.host.json --noEmit` → exit 0.

## Apply (HOST shell — the checkout is read-only inside the agent sandbox)

    cd ~/Projects/deepseek-harness
    git apply --check ~/Code/HPE/PCAI_LLM/dsh-relay-direct-foreign-tools.patch   # dry run
    git apply         ~/Code/HPE/PCAI_LLM/dsh-relay-direct-foreign-tools.patch
    git status --porcelain                                                      # 4 modified files

Optional but cheap, in the same shell:

    npx vitest run packages/core/tool-registry-ptc

## Rebuild (the host runs from `apps/cli/lib/bin.js`, so src alone changes nothing)

    cd ~/Projects/deepseek-harness
    pnpm run build

## Enable it for the ptc preset

`~/.dsh/profiles/web/cordis.patch.yml` is bind-mounted **read-only** into the agent sandbox (and the
running host shares that sandbox), so it can only be changed from a host shell. Use the script — it is
idempotent, backs the file up, and refuses to write a file that would not parse:

    python3 ~/Code/HPE/PCAI_LLM/apply-direct-foreign-tools.py

It turns this row (inside `- id: preset-ptc`):

    - id: tool-registry-ptc
      name: '@deepseek-ai/dsh-tool-registry-ptc'

into:

    - id: tool-registry-ptc
      name: '@deepseek-ai/dsh-tool-registry-ptc'
      config:
        # This route is the PCAI gateway relay (the provider sends
        # X-PCAI-Execute-Tools: 1), so gateway-relayed tools ARE directly
        # callable and the program-only instruction is false here.
        directForeignTools: true

Order matters: apply the patch and rebuild BEFORE adding the key — preset rows are validated against
the plugin schema at mount, and the old schema has no such key. (The built schema accepts it:
`Config({directForeignTools: true})` → `{..., "directForeignTools": true}`.)

## Restart

From a terminal OUTSIDE the harness (this ends every session, including this one):

    <your sandboxed launcher> web

## Verify (new session)

1. Ask for a relay tool without describing it first, e.g. "use prometheus__prom_query for
   `up`" — the model should call it at top level.
2. Check the system prompt no longer contains "is the only tool you can call directly"
   (session record: `system/message` in `~/.dsh/sessions/<workspace>/<id>/session.v4.jsonl.zstd`).
3. Confirm a `describe` still promotes, and that the next STEP keeps the tools (the gateway side of
   this fix: `tool_promotions` + `settings.relay.promoteTtlS`).

## Rollback

    git apply -R ~/Code/HPE/PCAI_LLM/dsh-relay-direct-foreign-tools.patch
    pnpm run build
    # and remove the directForeignTools key from the preset row
