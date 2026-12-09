# Account launcher

Replaces the sidebar account menu so that **Sign in** opens a configurable URL
(the harness deployment) instead of starting the DeepSeek cloud sign-in flow.

## The problem it solves

`ui-settings-account` renders the sidebar account menu:

| Entry | Behaviour | Configurable? |
|---|---|---|
| Settings | opens the settings panel | — |
| Feedback | opens `contactFormUrl` | **yes**, `ui-settings-account.config.contactFormUrl` |
| Sign in | starts the DeepSeek OAuth flow (`ctx.remote.account.startSignIn`) | **no** |

There is no `loginUrl` on that row — the live config schema exposes only
`contactFormUrl` / `contactSource` — so pointing "Sign in" somewhere else means
replacing the menu. That is what this bundle does.

## What it changes

`settings.launcher` is a **single** slot: one registration renders. The shipped
occupant registers at priority `0`, and the slot core sorts participants
ascending by priority and renders the first, so this bundle registers at `-1`
and takes the seat. Lower priority wins.

Everything else in the account feature keeps working: `settings.section` (the
Account settings page), the quota notice, the models sign-in choice and the
onboarding surfaces all still come from `ui-settings-account`. The
`settings.launcher.notifications` child slot is re-declared, so
`dsh-client-ui-account-notifications` keeps its seat.

Deliberately dropped, because this deployment never signs in to DeepSeek
(`llm-deepseek` is disabled and inference goes through the PCAI gateway): the
avatar, the signed-in label and the Sign out entry. Enable DeepSeek accounts and
you should disable this row to get the shipped menu back.

## Configuration

`loginUrl` comes from this row and is validated as an absolute http(s) URL; an
invalid value falls back to the default baked into `client.js`, so a typo in the
patch cannot produce a dead menu entry.

```yaml
- insert:
    - id: account-launcher
      name: '@local/dsh-account-launcher'
      config:
        loginUrl: https://deepseekharness.pcai-se-ai-application.hst.rdlabs.hpecorp.net
```

**The Feedback URL has one owner, and it is not this row.** `ui-settings-account`
publishes its resolved `contactFormUrl` on the page global
`__DSH_CONTACT_CONFIG__` for its own Client half; this bundle reads the same
global, so:

```yaml
- id: ui-settings-account
  config:
    contactFormUrl: https://github.com/ai-solution-eng/tools/tree/main/deepseek-harness
```

drives Feedback in *both* menus. Keep that row even though this bundle shadows
the shipped menu — it is the fallback if this row is ever disabled, and without
it the shipped menu falls back to DeepSeek's built-in Feishu form.

Resolution order for Feedback: this row's `contactFormUrl` (a deliberate
divergence) → the shared global → this bundle's default. Note that Feedback here
opens the URL verbatim; the shipped menu additionally appends device/version
query parameters.

## Turning it off

Disable the row and the shipped menu returns:

```yaml
- id: account-launcher
  disabled: true
```

## Notes

- No Host route, no fetch, no credentials: the Client half only calls
  `window.open(url, '_blank', 'noopener,noreferrer')`.
- Styling uses `--dsw-alias-*` / `--dsw-specific-menu` tokens only, so light and
  dark themes are inherited.
- The popup is positioned `fixed` from the trigger's viewport rect rather than
  portalled: the sidebar clips its own overflow, and a fixed box escapes it
  without a dependency on `react-dom`.
