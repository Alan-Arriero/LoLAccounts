// Runs only inside the owned Riot renderer. Never return credentials or tokens.
(() => {
  const state = { result: "pending" };
  const field = name => document.querySelector(`input[name="${name}"]`);
  const props = input => input?.[Object.keys(input).find(k => k.startsWith("__reactProps$"))];
  const windowAction = name => window.riotInvoke({ request: JSON.stringify({ name, params: [] }) });
  globalThis.__leagueAccountsLogin = {
    ready: () => !!field("username") && !!field("password")
      && document.querySelector('[data-testid="login-form"]')?.dataset.loggingIn === "false",
    bindingTarget(script, source) {
      let url = script.src;
      let exportName = source.slice(-30000).match(/getBinding as ([\w$]+)/)?.[1];
      if (!exportName) {
        for (const [, names, from] of source.matchAll(/import\s*\{([^}]*)\}\s*from\s*["']([^"']+)["']/g)) {
          for (const specifier of names.split(",")) {
            const [imported, local = imported] = specifier.trim().split(/\s+as\s+/);
            if (local === "getBinding") {
              url = new URL(from, script.src).href;
              exportName = imported;
              break;
            }
          }
          if (exportName) break;
        }
      }
      return exportName ? { url, exportName } : null;
    },
    async fill(username, password) {
      if (navigator.webdriver) return false;
      const deadline = Date.now() + 10000;
      let script;
      while (Date.now() < deadline) {
        script = [...document.scripts].find(s => new URL(s.src || location.href).pathname.endsWith("/renderer.js"));
        if (this.ready() && script) break;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      if (!script || !this.ready()) return false;
      const source = await (await fetch(script.src)).text();
      const target = this.bindingTarget(script, source);
      if (!target) return false;
      const module = await import(target.url);
      const getBinding = module[target.exportName];
      if (typeof getBinding !== "function") return false;
      const binding = getBinding();
      if (typeof binding?.post !== "function") return false;
      while (Date.now() < deadline && !["username", "password"].every(name => {
        const input = field(name);
        return input && !input.disabled && typeof props(input)?.onChange === "function";
      })) await new Promise(resolve => setTimeout(resolve, 100));
      if (!["username", "password"].every(name => {
        const input = field(name);
        return input && !input.disabled && typeof props(input)?.onChange === "function";
      })) return false;
      const original = binding.post;
      // Capture fixed response categories before Riot resets its auth session.
      // Recheck the actual submitted account as well as the visible field state.
      binding.post = async function(route, body, ...rest) {
        if (route !== "/rso-authenticator/v1/authentication/riot-identity/complete") return original.call(this, route, body, ...rest);
        try {
          if (body?.username !== username || body?.password !== password) {
            state.result = "changed";
            throw new Error("login_target_changed");
          }
          password = "";
          const result = await original.call(this, route, body, ...rest);
          const error = typeof result?.error === "string" ? result.error.toLowerCase() : "";
          state.result = error.includes("captcha") ? "captcha_rejected"
            : error.includes("rate") ? "rate_limited" : error ? "rejected"
              : result?.type === "multifactor" ? "verification"
                : result?.type === "success" ? "success" : "pending";
          return result;
        } catch (error) {
          if (state.result === "pending") state.result = "rejected";
          throw error;
        } finally { password = ""; binding.post = original; }
      };
      windowAction("Window.Minimize");
      for (const [name, value] of [["username", username], ["password", password]]) {
        const input = field(name);
        const onChange = props(input)?.onChange;
        if (typeof onChange !== "function" || input.disabled) return false;
        input.value = value;
        onChange({ target: input, currentTarget: input });
        await new Promise(resolve => setTimeout(resolve, 0));
      }
      const valuesDeadline = Date.now() + 5000;
      while (Date.now() < valuesDeadline) {
        if ([["username", username], ["password", password]].every(([name, value]) =>
          field(name)?.value === value && props(field(name))?.value === value)) return true;
        await new Promise(resolve => setTimeout(resolve, 100));
      }
      return false;
    },
    submit() {
      const form = field("password")?.form;
      if (!form) return false;
      form.requestSubmit();
      return true;
    },
    status() {
      // The first auth response can request MFA, then the native UI can reset
      // after rejection or expiry. Current failures must override that snapshot.
      if (!["pending", "success", "verification"].includes(state.result)) return state.result;
      if (field("password") && !field("password").value && document.querySelector('[data-testid="login-form-error-tooltip"]')) return "rejected";
      const overlay = document.querySelector('[aria-label="hcaptcha challenge"]');
      const captcha = !!overlay && overlay.getBoundingClientRect().width > 0
        && getComputedStyle(overlay).visibility !== "hidden" && getComputedStyle(overlay).opacity !== "0";
      if (captcha || state.result === "verification") return "verification";
      return state.result;
    },
    showVerification() { windowAction("Window.Restore"); windowAction("Window.Show"); },
  };
  return true;
})()

// Adapted from Tariolle/LeagueAccounts (MIT); see THIRD_PARTY_NOTICES.md.
