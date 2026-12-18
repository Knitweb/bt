const state = {
  pair: "PULSE/BT",
  baseSymbol: "PULSE",
  quoteSymbol: "BT",
  peers: [],
  orders: [],
  trades: [],
  wallet: null,
  basket: [
    { name: "EUR seed anchor", weight: 0.38, value: 100.0, color: "#55c5df" },
    { name: "Trade FX", weight: 0.24, value: 99.4, color: "#a58cff" },
    { name: "Crypto trade", weight: 0.18, value: 103.2, color: "#39c980" },
    { name: "Commodities", weight: 0.20, value: 101.8, color: "#e8b74d" },
  ],
  safety: [
    {
      tone: "ok",
      title: "Signed PULSE dry-run ready",
      text: "Orders are signed locally, matched deterministically, and checked against identified actor and trust evidence.",
    },
    {
      tone: "block",
      title: "Real PULSE funds blocked",
      text: "No audited Knitweb escrow adapter is configured, so this page will not claim production settlement safety.",
    },
    {
      tone: "ok",
      title: "PULSE integer model",
      text: "The Python core stores PULSE with 18-decimal integer atoms; the browser sandbox keeps display amounts compact.",
    },
  ],
  proof: [
    {
      title: "Replayable market",
      text: "The same signed orders, trust floors, and actor records should rebuild the same book and fills on every conforming node.",
    },
    {
      title: "Fairness mode",
      text: "This prototype uses deterministic price-time priority; production markets should add batch auctions or commit-reveal for high-value flow.",
    },
    {
      title: "Instant is not final",
      text: "The receiver can see a signed acceptance immediately, but finality only exists after a settlement receipt is verified.",
    },
  ],
  sovereign: [
    {
      title: "Release identity",
      text: "A valid release is the commit, signed tag when present, bundle hash, and manifest; a GitHub URL is only one route.",
    },
    {
      title: "Offline recovery",
      text: "The source bundle script creates a self-contained Git bundle that can be verified and cloned without GitHub.",
    },
    {
      title: "Mirror plan",
      text: "BT should publish Forgejo, bare Git, Radicle, IPFS, BitTorrent, and Software Heritage identifiers for each major release.",
    },
  ],
};

const PREFS = { lang: "bt.lang", simple: "bt.simple" };
const NODE_POLL_MS = 3000;
const LOCAL_HOSTS = ["127.0.0.1", "localhost", "[::1]"];

function readPref(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writePref(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Storage blocked: the choice lasts for this visit only.
  }
}

function pageLang() {
  const lang = document.documentElement.lang;
  return lang in BTMeshStatus.STRINGS ? lang : "en";
}

function simpleView() {
  return document.documentElement.dataset.view === "simple";
}

function plain(key, values) {
  return BTSimpleMode.text(key, pageLang(), values);
}

function deviceName(peer) {
  if (state.wallet && peer === state.wallet.peer) return plain("you");
  return plain("device", { n: state.peers.findIndex((item) => item.peer === peer) + 1 });
}

const encoder = new TextEncoder();
const SCALE = 100000000n;
const MAX_ATOMS = 888888n * SCALE;

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

async function sha256Hex(value) {
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(typeof value === "string" ? value : canonical(value)));
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

function b64(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes)));
}

async function exportPublicKey(key) {
  const raw = await crypto.subtle.exportKey("raw", key);
  return b64(raw);
}

async function newWallet(label, trust, note, actorType = "person") {
  const keys = await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    true,
    ["sign", "verify"],
  );
  const publicKey = await exportPublicKey(keys.publicKey);
  const peer = `peer_${(await sha256Hex(publicKey)).slice(0, 18)}`;
  return { actorType, label, trust, note, peer, publicKey, keys };
}

async function signPayload(wallet, payload) {
  const signature = await crypto.subtle.sign(
    { name: "ECDSA", hash: "SHA-256" },
    wallet.keys.privateKey,
    encoder.encode(canonical(payload)),
  );
  return b64(signature);
}

async function verifyPayload(publicKeyText, payload, signatureText) {
  const raw = Uint8Array.from(atob(publicKeyText), (char) => char.charCodeAt(0));
  const signature = Uint8Array.from(atob(signatureText), (char) => char.charCodeAt(0));
  const publicKey = await crypto.subtle.importKey(
    "raw",
    raw,
    { name: "ECDSA", namedCurve: "P-256" },
    false,
    ["verify"],
  );
  return crypto.subtle.verify(
    { name: "ECDSA", hash: "SHA-256" },
    publicKey,
    signature,
    encoder.encode(canonical(payload)),
  );
}

function nowSeconds() {
  return Math.floor(Date.now() / 1000);
}

function fmt(value, digits = 2) {
  return Number(value).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function parseAtoms(value) {
  const text = String(value).trim().replace(",", ".");
  if (!/^\d+(\.\d{0,8})?$/.test(text)) throw new Error("invalid atom amount");
  const [whole, frac = ""] = text.split(".");
  const atoms = BigInt(whole) * SCALE + BigInt(frac.padEnd(8, "0"));
  if (atoms <= 0n || atoms > MAX_ATOMS) throw new Error("amount out of range");
  return atoms;
}

function formatAtoms(atoms) {
  const value = BigInt(atoms);
  const whole = value / SCALE;
  const frac = value % SCALE;
  return `${whole}.${String(frac).padStart(8, "0")}`;
}

function basketIndex() {
  return state.basket.reduce((sum, item) => sum + item.weight * item.value, 0);
}

async function makeOrder(wallet, side, price, quantity, trustMin, nonce) {
  const minQuantity = Math.min(Number(quantity), 10);
  const payload = {
    created_at: nowSeconds(),
    expires_at: nowSeconds() + 3600,
    maker: wallet.peer,
    min_quantity_atoms: String(parseAtoms(String(minQuantity))),
    nonce,
    pair: state.pair,
    price_atoms: String(parseAtoms(price)),
    quantity_atoms: String(parseAtoms(quantity)),
    side,
    trust_min: Number(trustMin),
  };
  const signature = await signPayload(wallet, payload);
  const id = `ord_${(await sha256Hex({ payload, signature })).slice(0, 24)}`;
  return {
    id,
    payload,
    publicKey: wallet.publicKey,
    signature,
    remainingAtoms: BigInt(payload.quantity_atoms),
    status: "open",
  };
}

function peerTrust(peer) {
  const found = state.peers.find((item) => item.peer === peer);
  return found ? found.trust : 0;
}

async function verifyOrder(order) {
  const peerHash = `peer_${(await sha256Hex(order.publicKey)).slice(0, 18)}`;
  return peerHash === order.payload.maker && verifyPayload(order.publicKey, order.payload, order.signature);
}

function matchOrders() {
  state.trades = [];
  for (const order of state.orders) {
    order.remainingAtoms = BigInt(order.payload.quantity_atoms);
    order.status = "open";
  }

  while (true) {
    const bids = state.orders
      .filter((order) => order.status === "open" && order.payload.side === "buy")
      .sort((a, b) => Number(BigInt(b.payload.price_atoms) - BigInt(a.payload.price_atoms)) || a.payload.created_at - b.payload.created_at || a.id.localeCompare(b.id));
    const asks = state.orders
      .filter((order) => order.status === "open" && order.payload.side === "sell")
      .sort((a, b) => Number(BigInt(a.payload.price_atoms) - BigInt(b.payload.price_atoms)) || a.payload.created_at - b.payload.created_at || a.id.localeCompare(b.id));

    let matched = null;
    for (const bid of bids) {
      for (const ask of asks) {
        const quantityAtoms = bid.remainingAtoms < ask.remainingAtoms ? bid.remainingAtoms : ask.remainingAtoms;
        const trustOk = peerTrust(ask.payload.maker) >= bid.payload.trust_min && peerTrust(bid.payload.maker) >= ask.payload.trust_min;
        if (BigInt(bid.payload.price_atoms) >= BigInt(ask.payload.price_atoms) && trustOk) {
          matched = { bid, ask, quantityAtoms };
          break;
        }
      }
      if (matched) break;
    }

    if (!matched) break;
    const { bid, ask, quantityAtoms } = matched;
    const resting = bid.payload.created_at <= ask.payload.created_at ? bid : ask;
    const priceAtoms = BigInt(resting.payload.price_atoms);
    bid.remainingAtoms -= quantityAtoms;
    ask.remainingAtoms -= quantityAtoms;
    if (bid.remainingAtoms <= 0n) bid.status = "filled";
    if (ask.remainingAtoms <= 0n) ask.status = "filled";
    const quoteAtoms = (priceAtoms * quantityAtoms + SCALE - 1n) / SCALE;
    state.trades.push({
      id: `trd_${state.trades.length + 1}_${bid.id.slice(-4)}${ask.id.slice(-4)}`,
      priceAtoms,
      quantityAtoms,
      quoteAtoms,
      bid,
      ask,
      status: "settlement planned",
    });
  }
}

function drawMarket() {
  const canvas = document.getElementById("marketCanvas");
  const ctx = canvas.getContext("2d");
  const width = canvas.width;
  const height = canvas.height;
  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = "#151922";
  ctx.fillRect(0, 0, width, height);

  ctx.strokeStyle = "#2b3340";
  ctx.lineWidth = 1;
  for (let i = 1; i < 6; i += 1) {
    const y = (height / 6) * i;
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(width, y);
    ctx.stroke();
  }

  const mid = Number(document.getElementById("midPrice").dataset.value || 1.01);
  const points = Array.from({ length: 90 }, (_, index) => {
    const drift = Math.sin(index / 8) * 0.018 + Math.cos(index / 13) * 0.011;
    const basketPull = (basketIndex() - 100) * 0.0022;
    return mid + drift + basketPull;
  });
  const min = Math.min(...points) - 0.02;
  const max = Math.max(...points) + 0.02;
  ctx.strokeStyle = "#55c5df";
  ctx.lineWidth = 3;
  ctx.beginPath();
  points.forEach((point, index) => {
    const x = (width / (points.length - 1)) * index;
    const y = height - ((point - min) / (max - min)) * (height - 54) - 26;
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();

  const asks = state.orders.filter((order) => order.payload.side === "sell" && order.status === "open").slice(0, 12);
  const bids = state.orders.filter((order) => order.payload.side === "buy" && order.status === "open").slice(0, 12);
  const barWidth = width / 32;
  bids.forEach((order, index) => {
    const h = Math.min(180, Math.max(14, Number(order.remainingAtoms / SCALE) * 0.85));
    ctx.fillStyle = "rgba(57, 201, 128, 0.65)";
    ctx.fillRect(width / 2 - (index + 1) * barWidth, height - h - 18, barWidth - 5, h);
  });
  asks.forEach((order, index) => {
    const h = Math.min(180, Math.max(14, Number(order.remainingAtoms / SCALE) * 0.85));
    ctx.fillStyle = "rgba(255, 109, 101, 0.65)";
    ctx.fillRect(width / 2 + index * barWidth + 5, height - h - 18, barWidth - 5, h);
  });

  ctx.fillStyle = "#eef3f8";
  ctx.font = "20px system-ui, sans-serif";
  ctx.fillText(`${simpleView() ? plain("basket") : "BT basket"} ${fmt(basketIndex(), 2)}`, 24, 34);
  ctx.fillStyle = "#a8b3c2";
  ctx.font = "14px system-ui, sans-serif";
  ctx.fillText(simpleView() ? plain("chart") : "signed local order flow", 24, 58);
}

function renderBasket() {
  const node = document.getElementById("basketGrid");
  node.innerHTML = state.basket.map((item) => `
    <div class="basket-card" style="border-color:${item.color}">
      <span>${item.name} · ${(item.weight * 100).toFixed(0)}%</span>
      <strong>${fmt(item.value, 2)}</strong>
    </div>
  `).join("");
}

function renderTables() {
  const bids = state.orders
    .filter((order) => order.payload.side === "buy" && order.status === "open")
    .sort((a, b) => Number(BigInt(b.payload.price_atoms) - BigInt(a.payload.price_atoms)))
    .slice(0, 8);
  const asks = state.orders
    .filter((order) => order.payload.side === "sell" && order.status === "open")
    .sort((a, b) => Number(BigInt(a.payload.price_atoms) - BigInt(b.payload.price_atoms)))
    .slice(0, 8);

  document.getElementById("bidsBody").innerHTML = bids.map((order) => `
    <tr><td class="price-buy">${formatAtoms(order.payload.price_atoms)}</td><td>${formatAtoms(order.remainingAtoms)}</td><td>${order.payload.trust_min}</td></tr>
  `).join("");
  document.getElementById("asksBody").innerHTML = asks.map((order) => `
    <tr><td class="price-sell">${formatAtoms(order.payload.price_atoms)}</td><td>${formatAtoms(order.remainingAtoms)}</td><td>${order.payload.trust_min}</td></tr>
  `).join("");
  const simple = simpleView();
  const orders = bids.length + asks.length;
  document.getElementById("bookCount").textContent = simple ? plain("orders", { n: orders }) : `${orders} orders`;

  document.getElementById("tradesBody").innerHTML = state.trades.map((trade) => `
    <tr><td>${formatAtoms(trade.priceAtoms)}</td><td>${formatAtoms(trade.quantityAtoms)}</td><td>${formatAtoms(trade.quoteAtoms)}</td><td>${simple ? plain("practice") : trade.status}</td></tr>
  `).join("");
  const fills = state.trades.length;
  document.getElementById("tradeCount").textContent = simple ? plain("deal_count", { n: fills }) : `${fills} fills`;
}

function renderTrust() {
  if (simpleView()) {
    // Simple view: a device name and a trust meter, no keys, roles or evidence notes.
    document.getElementById("peerCount").textContent = plain("devices", { n: state.peers.length });
    document.getElementById("trustList").innerHTML = state.peers.map((peer) => `
      <article class="trust-card">
        <div class="trust-row"><strong>${deviceName(peer.peer)}</strong></div>
        <div class="trust-row"><span>${plain("trust")}</span><span>${peer.trust}/100</span></div>
        <div class="meter"><span style="width:${peer.trust}%"></span></div>
      </article>
    `).join("");
    return;
  }
  document.getElementById("peerCount").textContent = `${state.peers.length} peers`;
  document.getElementById("trustList").innerHTML = state.peers.map((peer) => `
    <article class="trust-card">
      <div class="trust-row"><strong>${peer.label}</strong><span>${peer.actorType}</span></div>
      <div class="trust-row"><span>Trust</span><span>${peer.trust}/100</span></div>
      <div class="meter"><span style="width:${peer.trust}%"></span></div>
      <p>${peer.note}</p>
      <div class="peer-id">${peer.peer}</div>
    </article>
  `).join("");
}

function renderSafety() {
  const items = simpleView()
    ? [
      { tone: "ok", title: plain("safe_title"), text: plain("safe_text") },
      { tone: "block", title: plain("blocked_title"), text: plain("blocked_text") },
    ]
    : state.safety;
  document.getElementById("safetyList").innerHTML = items.map((item) => `
    <article class="safety-item safety-${item.tone}">
      <strong>${item.title}</strong>
      <p>${item.text}</p>
    </article>
  `).join("");
}

function renderProofPanels() {
  document.getElementById("proofList").innerHTML = state.proof.map((item) => `
    <article class="proof-item">
      <strong>${item.title}</strong>
      <p>${item.text}</p>
    </article>
  `).join("");
  document.getElementById("sovereignList").innerHTML = state.sovereign.map((item) => `
    <article class="proof-item">
      <strong>${item.title}</strong>
      <p>${item.text}</p>
    </article>
  `).join("");
}

function renderSettlement() {
  const latest = state.trades.at(-1);
  const node = document.getElementById("settlementText");
  if (simpleView()) {
    node.textContent = latest
      ? plain("deal", {
        seller: deviceName(latest.ask.payload.maker),
        buyer: deviceName(latest.bid.payload.maker),
        quantity: fmt(Number(latest.quantityAtoms) / Number(SCALE), 2),
        quote: fmt(Number(latest.quoteAtoms) / Number(SCALE), 2),
      })
      : plain("no_deal");
    return;
  }
  if (!latest) {
    node.textContent = "Waiting for a matched trade.";
    return;
  }
  node.textContent = `${latest.ask.payload.maker.slice(0, 13)} signs a ${formatAtoms(latest.quantityAtoms)} PULSE lock plan; ${latest.bid.payload.maker.slice(0, 13)} is instant accepted for ${formatAtoms(latest.quoteAtoms)} BT only as a signed dry-run until Knitweb escrow is audited.`;
}

function renderTopline() {
  const open = state.orders.filter((order) => order.status === "open");
  const bestBid = Math.max(...open.filter((order) => order.payload.side === "buy").map((order) => Number(BigInt(order.payload.price_atoms)) / 100000000), 0);
  const bestAsk = Math.min(...open.filter((order) => order.payload.side === "sell").map((order) => Number(BigInt(order.payload.price_atoms)) / 100000000), 999999);
  const mid = bestBid && bestAsk < 999999 ? (bestBid + bestAsk) / 2 : 1.01;
  const midNode = document.getElementById("midPrice");
  midNode.textContent = fmt(mid, 2);
  midNode.dataset.value = String(mid);
  document.getElementById("basketIndex").textContent = fmt(basketIndex(), 2);
  const minTrust = Math.min(...state.orders.map((order) => Number(order.payload.trust_min)), 0);
  document.getElementById("trustFloor").textContent = `${minTrust}/100`;
  if (state.wallet) {
    document.getElementById("walletBadge").textContent = simpleView() ? plain("this_device") : state.wallet.peer.slice(0, 18);
  }
}

const ORDER_STATES = ["sealed", "passed_on", "trial", "real_funds"];

function meshCounts() {
  // The page's own counts. The page has no radio or relay link, so without a
  // node no device is nearby and every order signed here stays sealed on this
  // device. The node's status endpoint is read-only, so these orders stay
  // here even while a node is live. The real-funds gate is closed in the
  // sandbox, so every order is a signed dry-run. The browser key is P-256, so
  // this device stays profileless on BT and shares no profile.
  const own = state.orders.filter((order) => state.wallet && order.payload.maker === state.wallet.peer);
  return { nearby: 0, relays: 0, pending: own.length, profile: false, sealed_orders: own.length, trial_orders: own.length };
}

function meshLine(item, node = document.createElement("li")) {
  node.className = `mesh-line mesh-${item.tone}`;
  node.dataset.state = item.state;
  const icon = document.createElement("span");
  icon.className = "mesh-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = item.icon;
  const text = document.createElement("span");
  text.className = "mesh-text";
  text.textContent = item.text;
  node.replaceChildren(icon, text);
  return node;
}

function meshLines(counts, lang) {
  // The simple view says "practice order" where the status line says dry-run.
  return BTMeshStatus.describe(counts, lang).map((item) => (
    simpleView() && item.state === "trial" ? { ...item, text: plain("trial", { n: counts.trial_orders }) } : item
  ));
}

function renderMesh() {
  // Badge and details come from a live node when there is one, else from the
  // page. The ticket always shows the orders signed on this page.
  const lang = pageLang();
  const own = meshLines(meshCounts(), lang);
  const lines = state.node ? meshLines(state.node, lang) : own;
  document.getElementById("meshStatus").dataset.source = state.node ? "node" : "page";
  meshLine(lines[0], document.getElementById("meshBadge"));
  document.getElementById("meshDetails").replaceChildren(...lines.map((item) => meshLine(item)));
  document.getElementById("ticketStatus").replaceChildren(
    ...own.filter((item) => ORDER_STATES.includes(item.state)).map((item) => meshLine(item)),
  );
}

function nodeCounts(data) {
  // Accept only the MeshStatus fields, with the right types; anything else
  // counts as no node.
  if (!data || typeof data !== "object") return null;
  const counts = {};
  for (const [key, fallback] of Object.entries(BTMeshStatus.FIELDS)) {
    const value = data[key];
    const valid = typeof fallback === "boolean" ? typeof value === "boolean" : Number.isSafeInteger(value) && value >= 0;
    if (!valid) return null;
    counts[key] = value;
  }
  return counts;
}

async function pollNode() {
  // A node serves this page and its status from the same origin (bt
  // status-demo --docs docs). No answer means no node: the page falls back
  // to its own offline counts. A 404 means this origin is no node: stop.
  let counts = null;
  try {
    const response = await fetch("status", {
      cache: "no-store",
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(NODE_POLL_MS - 500),
    });
    if (response.status === 404) clearInterval(state.nodeTimer);
    else if (response.ok) counts = nodeCounts(await response.json());
  } catch {
    counts = null;
  }
  if (JSON.stringify(counts) !== JSON.stringify(state.node)) {
    state.node = counts;
    renderMesh();
  }
}

function applyView() {
  for (const node of document.querySelectorAll("[data-plain]")) {
    if (node.dataset.expert === undefined) node.dataset.expert = node.textContent;
    node.textContent = simpleView() ? plain(node.dataset.plain) : node.dataset.expert;
  }
  document.getElementById("simpleToggle").checked = simpleView();
  document.getElementById("langSelect").value = pageLang();
}

function setView(simple, lang) {
  document.documentElement.lang = lang in BTMeshStatus.STRINGS ? lang : "en";
  document.documentElement.dataset.view = simple ? "simple" : "expert";
  writePref(PREFS.lang, pageLang());
  writePref(PREFS.simple, simple ? "1" : "0");
  applyView();
  render();
}

function render() {
  matchOrders();
  renderTopline();
  renderBasket();
  renderTables();
  renderTrust();
  renderSafety();
  renderProofPanels();
  renderSettlement();
  renderMesh();
  drawMarket();
}

async function seed() {
  state.peers = [
    await newWallet("Amsterdam person", 82, "Identified person with Knitweb reserve evidence.", "person"),
    await newWallet("Lisbon agent", 76, "Agent with an identified owner person and prior PULSE settlement history.", "owned agent"),
    await newWallet("VoteBank DAO", 88, "DAO actor authorised by vBank governance.", "votebank dao"),
  ];
  state.wallet = await newWallet("Browser person", 72, "Local identified PULSE session key.", "person");
  state.peers.push(state.wallet);

  const [amsterdam, lisbon, tallinn] = state.peers;
  state.orders = [
    await makeOrder(amsterdam, "sell", 1.00, 250, 70, "seed-1"),
    await makeOrder(lisbon, "sell", 1.02, 180, 72, "seed-2"),
    await makeOrder(tallinn, "sell", 1.04, 120, 65, "seed-3"),
    await makeOrder(lisbon, "buy", 1.01, 260, 70, "seed-4"),
    await makeOrder(amsterdam, "buy", 0.99, 150, 75, "seed-5"),
  ];
  render();
}

async function handleSubmit(event) {
  event.preventDefault();
  const side = document.getElementById("sideInput").value;
  const price = Number(document.getElementById("priceInput").value);
  const quantity = Number(document.getElementById("quantityInput").value);
  const trust = Number(document.getElementById("trustInput").value);
  if (!Number.isFinite(price) || price <= 0 || !Number.isFinite(quantity) || quantity <= 0) return;

  const order = await makeOrder(state.wallet, side, price, quantity, trust, `local-${Date.now()}`);
  if (!(await verifyOrder(order))) return;
  state.orders.push(order);
  render();
}

document.getElementById("trustInput").addEventListener("input", (event) => {
  document.getElementById("trustOutput").textContent = event.target.value;
});

document.getElementById("orderForm").addEventListener("submit", handleSubmit);
document.getElementById("seedButton").addEventListener("click", seed);
document.getElementById("simpleToggle").addEventListener("change", (event) => setView(event.target.checked, pageLang()));
document.getElementById("langSelect").addEventListener("change", (event) => setView(simpleView(), event.target.value));
window.addEventListener("resize", drawMarket);

// Expert view and the page's language are the default; a stored choice wins.
document.documentElement.lang = readPref(PREFS.lang) in BTMeshStatus.STRINGS ? readPref(PREFS.lang) : pageLang();
document.documentElement.dataset.view = readPref(PREFS.simple) === "1" ? "simple" : "expert";
applyView();
seed();
if (LOCAL_HOSTS.includes(location.hostname)) {
  state.nodeTimer = setInterval(pollNode, NODE_POLL_MS);
  pollNode();
}
