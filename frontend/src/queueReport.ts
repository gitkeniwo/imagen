// What the desktop shell needs to know about the in-memory queue. On a cloud
// library ⌘Q is held back only by `queued`, and the menu bar shows `running`:
// so `queued` counts only tasks not yet submitted to the server, and anything
// submitted (waiting for a slot there included) is `running`.
export function queueCounts(tasks: readonly { status: string }[]): { queued: number; running: number } {
  let queued = 0;
  let running = 0;
  for (const { status } of tasks) {
    if (status === "pending") queued += 1;
    else if (status === "running" || status === "cancelling") running += 1;
  }
  return { queued, running };
}
