/* Plain-language mesh and relay status (#84): the browser copy of
 * MeshStatus.describe in src/bt/status.py. tests/test_mesh_status.py checks
 * that both give the same lines for the same counts. */
(function () {
  const ICONS = {
    connected: "⇄", nearby: "⇄", offline: "⊘", offline_idle: "⊘",
    sending: "✉", sent: "✓", urgent: "⚑", mailbox: "⌂", late: "◷",
    profile: "◉", no_profile: "○", sealed: "⧖", passed_on: "✓",
    trial: "⚗", real_funds: "¤",
  };

  const TONES = {
    connected: "ok", nearby: "ok", offline: "wait", offline_idle: "info",
    sending: "wait", sent: "ok", urgent: "info", mailbox: "info", late: "warn",
    profile: "info", no_profile: "info", sealed: "wait", passed_on: "ok",
    trial: "info", real_funds: "warn",
  };

  const STRINGS = {
    en: {
      connected: "Connected to {nearby} via {relays}",
      nearby: "Connected to {nearby} nearby, no relay",
      offline: "Offline — messages wait in the mailbox ({pending})",
      offline_idle: "Offline — nothing waiting to be sent",
      sending: "Waiting to be sent ({pending})",
      sent: "Everything is sent",
      urgent: "Urgent messages go first ({urgent})",
      mailbox: "Keeping mail for devices that are offline ({mailbox})",
      late: "Arrived too late and left out ({late})",
      profile: "Profile shared with the network",
      no_profile: "No profile shared — this device still passes messages on",
      sealed: "Order sealed, will be sent when a device is in reach ({sealed_orders})",
      passed_on: "Order passed on to the network ({sent_orders})",
      trial: "Order is a trial (dry-run), no money moves ({trial_orders})",
      real_funds: "Order uses real money ({real_orders})",
    },
    nl: {
      connected: "Verbonden met {nearby} via {relays}",
      nearby: "Verbonden met {nearby} in de buurt, zonder relay",
      offline: "Offline — berichten wachten in de postbus ({pending})",
      offline_idle: "Offline — er wacht niets op verzending",
      sending: "Wacht op verzending ({pending})",
      sent: "Alles is verstuurd",
      urgent: "Spoedberichten gaan voor ({urgent})",
      mailbox: "Bewaart post voor apparaten die offline zijn ({mailbox})",
      late: "Te laat binnengekomen, niet meegenomen ({late})",
      profile: "Profiel gedeeld met het netwerk",
      no_profile: "Geen profiel gedeeld — dit apparaat geeft wel berichten door",
      sealed: "Order verzegeld, wordt verstuurd zodra er verbinding is ({sealed_orders})",
      passed_on: "Order doorgegeven aan het netwerk ({sent_orders})",
      trial: "Order is proefversie (dry-run), er gaat geen geld om ({trial_orders})",
      real_funds: "Order gebruikt echt geld ({real_orders})",
    },
  };

  const NOUNS = {
    en: { nearby: ["peer", "peers"], relays: ["relay", "relays"] },
    nl: { nearby: ["peer", "peers"], relays: ["relay", "relays"] },
  };

  const FIELDS = {
    nearby: 0, relays: 0, pending: 0, urgent: 0, mailbox: 0, late: 0, profile: false,
    sealed_orders: 0, sent_orders: 0, trial_orders: 0, real_orders: 0,
  };

  function states(counts) {
    const s = { ...FIELDS, ...counts };
    const out = s.nearby
      ? [s.relays ? "connected" : "nearby", s.pending ? "sending" : "sent"]
      : [s.pending ? "offline" : "offline_idle"];
    for (const key of ["urgent", "mailbox", "late"]) if (s[key]) out.push(key);
    out.push(s.profile ? "profile" : "no_profile");
    for (const [state, key] of [["sealed", "sealed_orders"], ["passed_on", "sent_orders"], ["trial", "trial_orders"], ["real_funds", "real_orders"]]) {
      if (s[key]) out.push(state);
    }
    return out;
  }

  function describe(counts, lang = "en") {
    const strings = STRINGS[lang] || STRINGS.en;
    const nouns = NOUNS[lang] || NOUNS.en;
    const values = { ...FIELDS, ...counts };
    for (const [key, [one, other]] of Object.entries(nouns)) {
      values[key] = `${values[key]} ${values[key] === 1 ? one : other}`;
    }
    return states(counts).map((state) => ({
      state,
      icon: ICONS[state],
      tone: TONES[state],
      text: strings[state].replace(/\{(\w+)\}/g, (_, key) => String(values[key])),
    }));
  }

  globalThis.BTMeshStatus = { FIELDS, ICONS, NOUNS, STRINGS, TONES, describe, states };
})();
