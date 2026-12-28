/**
 * Run `task` after the browser has painted a frame. The process map is laid out on the page's
 * thread; without this its loading state would not be on screen before the thread is busy.
 * Returns a cancel function for effect cleanup.
 */
export function runAfterPaint(task: () => void): () => void {
  let inner = 0;
  const outer = requestAnimationFrame(() => {
    inner = requestAnimationFrame(task);
  });
  return () => {
    cancelAnimationFrame(outer);
    if (inner) cancelAnimationFrame(inner);
  };
}
