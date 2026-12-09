/**
 * Host half of the account-launcher bundle.
 *
 * The Client module (declared by `dsh.client` in package.json) owns the whole
 * behaviour: it takes the `settings.launcher` seat and renders the menu. This
 * half exists because a bundle needs a loadable Host row; it registers no
 * service, no route and no tool.
 */
export function apply() {}
