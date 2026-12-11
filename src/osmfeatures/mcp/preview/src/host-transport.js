import { JSONRPCMessageSchema } from "@modelcontextprotocol/core";

// PostMessageTransport requires event.source === window.parent.
// Cursor's webview delivers host messages with source === window, so the
// official transport drops them. This is that transport with both sources.
export class HostPostMessageTransport {
  constructor() {
    this.onclose = undefined;
    this.onerror = undefined;
    this.onmessage = undefined;
    this._listener = (event) => {
      const source = event.source;
      if (source && source !== window.parent && source !== window) return;
      const parsed = JSONRPCMessageSchema.safeParse(event.data);
      if (parsed.success) {
        this.onmessage?.(parsed.data);
        return;
      }
      if (event.data?.jsonrpc === "2.0") {
        this.onerror?.(new Error("Invalid JSON-RPC message received"));
      }
    };
  }

  async start() {
    window.addEventListener("message", this._listener);
  }

  async send(message) {
    window.parent.postMessage(message, "*");
  }

  async close() {
    window.removeEventListener("message", this._listener);
    this.onclose?.();
  }
}
