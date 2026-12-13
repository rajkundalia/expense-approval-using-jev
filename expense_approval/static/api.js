"use strict";
window.JevReads = (() => {
  // A selection change invalidates every outstanding read, including errors.
  function createGate() {
    let generation = 0;
    const latest = new Map();
    return {
      invalidate() { generation += 1; },
      begin(panel, key) {
        const number = (latest.get(panel)?.number || 0) + 1;
        const ticket = { generation, number, key };
        latest.set(panel, ticket);
        return () => generation === ticket.generation && latest.get(panel) === ticket;
      },
    };
  }
  async function get(path, fetcher = window.fetch.bind(window)) {
    const response = await fetcher(path, { headers: { Accept: "application/json" } });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error?.message || "The read could not be completed.");
    return body;
  }
  return { createGate, get };
})();
