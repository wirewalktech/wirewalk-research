/* Anonymous Wirewalk page counts. Only a fixed site and page group leave the browser. */
(() => {
  "use strict";

  const endpoint = "https://wirewalk-orders.wirewalk-upload.workers.dev/event";
  const pages = {
    www: {
      about: "about", capabilities: "services", experience: "about", guides: "guides",
      infrastructure: "services", investigations: "writing", lab: "labs", partners: "services",
      procurement: "services", samples: "resources", "security-compliance": "services",
      services: "services", signal: "signal", "working-together": "services", writing: "writing"
    },
    ai: {
      "ai-adoption": "services", "ai-for-business": "services", assurance: "services",
      "how-it-works": "services", industries: "industries", simple: "simple", writing: "writing"
    },
    studio: {
      photography: "portfolio", video: "portfolio", audio: "portfolio", work: "portfolio",
      family: "services", business: "services", process: "services"
    },
    print: {},
    rentals: {
      area: "property", "the-house": "property", "house-rules": "property", rates: "rates"
    },
    forensics: {
      ediscovery: "services", engagement: "services", "evidence-handling": "resources",
      limits: "resources", matters: "services", method: "resources", rates: "rates",
      roles: "resources", scope: "services", security: "resources", "specimen-report": "resources",
      standby: "services", versions: "resources"
    },
    research: { hpc: "services", "research-ai": "services", pricing: "rates" }
  };

  const dns = /^([a-z]+)\.wirewalk\.com$/.exec(location.hostname);
  if (location.protocol !== "https:" || !dns || !Object.hasOwn(pages, dns[1])) return;
  const site = dns[1];
  if (window.__wirewalkTrafficSent || navigator.globalPrivacyControl === true) return;
  if ([navigator.doNotTrack, window.doNotTrack, navigator.msDoNotTrack]
    .some(value => /^(1|yes)$/i.test(String(value)))) return;
  if ([...document.querySelectorAll('meta[name="robots"]')]
    .some(meta => /\b(noindex|none)\b/i.test(meta.content))) return;

  const path = location.pathname.replace(/\/index\.html$/, "/");
  const section = path.split("/")[1]?.replace(/\.html$/, "");
  const group = path === "/" ? "home" : Object.hasOwn(pages[site], section) ? pages[site][section] : "";
  if (!group || !window.fetch) return;

  window.__wirewalkTrafficSent = true;
  fetch(endpoint, {
    method: "POST",
    body: JSON.stringify({ name: site + ".page-" + group }),
    headers: { "Content-Type": "text/plain;charset=UTF-8" },
    mode: "cors",
    credentials: "omit",
    referrerPolicy: "no-referrer",
    keepalive: true
  }).catch(() => {});
})();
