// Dropped-file ordering and drag-to-import batching.
//
// Finder gives the dropped files in its own order; the backend inserts files
// serially and assigns increasing ids, while the Library lists newest first
// (`id DESC`). Uploading a whole drop in reverse therefore puts the first file
// of the drop at the front of the Library, and a later drop still sorts above
// an earlier one.
//
// The input and output drop zones upload the same way (`uploadDropped` in
// api.ts) and turn the returned rows back, so their own lists keep the drop's
// order.
//
// No runtime imports: `npm test` runs this file under plain Node.

// Large drops go up in small sequential batches, so neither the webview nor
// the backend holds hundreds of files at once.
export const BATCH_FILES = 16;
export const BATCH_BYTES = 32 * 1024 * 1024;

/** The order to upload one drop in so the Library shows it in source order. */
export function reverseImportOrder<T>(files: T[]): T[] {
  return [...files].reverse();
}

export function importBatches<T extends { size: number }>(files: T[]): T[][] {
  const out: T[][] = [];
  let cur: T[] = [];
  let bytes = 0;
  for (const f of files) {
    if (cur.length && (cur.length >= BATCH_FILES || bytes + f.size > BATCH_BYTES)) {
      out.push(cur);
      cur = [];
      bytes = 0;
    }
    cur.push(f);
    bytes += f.size;
  }
  if (cur.length) out.push(cur);
  return out;
}
