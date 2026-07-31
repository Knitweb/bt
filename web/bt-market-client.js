/* Direct Web Bluetooth client for bt.market-beacon.v1. No wallet keys or
 * coordinates are sent automatically; all discovery begins with a user click. */
export const BT_MARKET_SERVICE = "e6e0b4c8-9591-4a0b-8b22-64c10ab40a01";
export const BT_MARKET_REQUEST = "e6e0b4c8-9591-4a0b-8b22-64c10ab40a02";
export const BT_MARKET_EVENT = "e6e0b4c8-9591-4a0b-8b22-64c10ab40a03";

const encoder = new TextEncoder();
const decoder = new TextDecoder();

export class BTMarketClient {
  constructor(onEvent = () => {}) { this.onEvent = onEvent; this.device = null; this.request = null; }
  supported() { return Boolean(navigator.bluetooth && window.isSecureContext); }
  async connect() {
    if (!this.supported()) throw new Error("Web Bluetooth requires Chromium, HTTPS and an active Bluetooth adapter.");
    this.device = await navigator.bluetooth.requestDevice({ filters: [{ services: [BT_MARKET_SERVICE] }] });
    this.device.addEventListener("gattserverdisconnected", () => this.onEvent({ type: "disconnected" }));
    const server = await this.device.gatt.connect();
    const service = await server.getPrimaryService(BT_MARKET_SERVICE);
    this.request = await service.getCharacteristic(BT_MARKET_REQUEST);
    const events = await service.getCharacteristic(BT_MARKET_EVENT);
    await events.startNotifications();
    events.addEventListener("characteristicvaluechanged", (event) => {
      try { this.onEvent(JSON.parse(decoder.decode(event.target.value))); } catch (_) { this.onEvent({ type: "invalid-event" }); }
    });
    this.onEvent({ type: "connected", name: this.device.name || "nearby market beacon" });
  }
  async send(record) {
    if (!this.request) throw new Error("Connect to a nearby market beacon first.");
    const bytes = encoder.encode(JSON.stringify(record));
    if (bytes.length > 480) throw new Error("BT market request exceeds one GATT frame; publish a CID-backed record instead.");
    await this.request.writeValueWithResponse(bytes);
  }
  disconnect() { if (this.device?.gatt?.connected) this.device.gatt.disconnect(); }
}
