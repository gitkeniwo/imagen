// Dropped-file ordering.
//
// Finder gives the dropped files in its own order; the backend inserts files
// serially and assigns increasing ids, while the Library lists newest first
// (`id DESC`). Uploading a whole drop in reverse therefore puts the first file
// of the drop at the front of the Library, and a later drop still sorts above
// an earlier one.
//
// The input and output drop zones upload the same way (`reversed` in
// uploadQueue.ts) and get the rows back in drop order, so their own lists keep
// the drop's order.
//
// No runtime imports: `npm test` runs this file under plain Node.

/** The order to upload one drop in so the Library shows it in source order. */
export function reverseImportOrder<T>(files: T[]): T[] {
  return [...files].reverse();
}
