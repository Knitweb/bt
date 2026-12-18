/* Simple view for the trade page (#84): plain labels in English and Dutch
 * for Low-literacy roles. Elements with data-plain="<key>" show TEXT[lang][key]
 * in the simple view and their own expert text otherwise. Device IDs become
 * "you" or "device N". tests/test_simple_mode.py checks that no label uses
 * protocol jargon and that both languages have every key. */
(function () {
  const TEXT = {
    en: {
      subline: "Buy and sell PULSE",
      basket: "price index",
      trust_floor: "lowest trust",
      market_mode: "Practice market on this device",
      start_over: "Start over",
      order: "Your order",
      side: "Buy or sell",
      buy: "Buy PULSE",
      sell: "Sell PULSE",
      price: "Price",
      quantity: "Amount",
      min_trust: "Trust you need",
      confirm_order: "Confirm order",
      next_steps: "What happens next",
      no_deal: "No deal yet.",
      deal: "{seller} sells {quantity} PULSE to {buyer} for {quote} BT. This is practice: no money moves.",
      offers: "Offers",
      for_sale: "For sale",
      wanted: "Wanted",
      trust: "Trust",
      deals: "Deals",
      state: "State",
      practice: "practice, no money moves",
      safety: "Safety",
      no_real_money: "No real money",
      safe_title: "Practice works",
      safe_text: "Your order is checked on this device. Nobody can change it.",
      blocked_title: "Real money is switched off",
      blocked_text: "This page cannot move real money yet.",
      footer: "Practice market in your browser. No real money moves.",
      chart: "orders on this device",
      you: "You",
      this_device: "This device",
      device: "Device {n}",
      devices: "{n} devices",
      orders: "{n} orders",
      deal_count: "{n} deals",
    },
    nl: {
      subline: "PULSE kopen en verkopen",
      basket: "prijsindex",
      trust_floor: "laagste vertrouwen",
      market_mode: "Oefenmarkt op dit apparaat",
      start_over: "Opnieuw beginnen",
      order: "Jouw order",
      side: "Kopen of verkopen",
      buy: "PULSE kopen",
      sell: "PULSE verkopen",
      price: "Prijs",
      quantity: "Aantal",
      min_trust: "Vertrouwen dat je nodig hebt",
      confirm_order: "Order bevestigen",
      next_steps: "Wat er nu gebeurt",
      no_deal: "Nog geen afspraak.",
      deal: "{seller} verkoopt {quantity} PULSE aan {buyer} voor {quote} BT. Dit is oefenen: er gaat geen geld om.",
      offers: "Aanbod",
      for_sale: "Te koop",
      wanted: "Gevraagd",
      trust: "Vertrouwen",
      deals: "Afspraken",
      state: "Stand",
      practice: "oefening, er gaat geen geld om",
      safety: "Veiligheid",
      no_real_money: "Geen echt geld",
      safe_title: "Oefenen werkt",
      safe_text: "Je order wordt op dit apparaat gecontroleerd. Niemand kan hem veranderen.",
      blocked_title: "Echt geld staat uit",
      blocked_text: "Deze pagina kan nog geen echt geld verplaatsen.",
      footer: "Oefenmarkt in je browser. Er gaat geen echt geld om.",
      chart: "orders op dit apparaat",
      you: "Jij",
      this_device: "Dit apparaat",
      device: "Apparaat {n}",
      devices: "{n} apparaten",
      orders: "{n} orders",
      deal_count: "{n} afspraken",
    },
  };

  function text(key, lang = "en", values = {}) {
    const strings = TEXT[lang] || TEXT.en;
    return (strings[key] ?? TEXT.en[key] ?? key).replace(/\{(\w+)\}/g, (_, name) => String(values[name]));
  }

  globalThis.BTSimpleMode = { TEXT, text };
})();
