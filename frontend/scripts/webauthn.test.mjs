import assert from "node:assert/strict";
import { test } from "node:test";
import {
  base64UrlToBuffer,
  bufferToBase64Url,
  isUserCancelError,
} from "../src/webauthn.ts";

test("base64url round-trip handles all byte values and lengths", () => {
  for (const len of [0, 1, 2, 3, 4, 31, 32, 64, 256]) {
    const src = new Uint8Array(len);
    for (let i = 0; i < len; i++) {
      src[i] = (i * 37 + 13) & 0xff;
    }
    const encoded = bufferToBase64Url(src);
    assert.equal(encoded.includes("="), false);
    assert.equal(encoded.includes("+"), false);
    assert.equal(encoded.includes("/"), false);
    const decoded = new Uint8Array(base64UrlToBuffer(encoded));
    assert.deepEqual(decoded, src);
  }
});

test("base64UrlToBuffer handles ArrayBuffer views with byteOffset", () => {
  const full = new Uint8Array([10, 20, 30, 40, 50]);
  const slice = full.subarray(1, 4);
  const encoded = bufferToBase64Url(slice);
  assert.deepEqual(new Uint8Array(base64UrlToBuffer(encoded)), new Uint8Array([20, 30, 40]));
});

test("isUserCancelError matches NotAllowedError and AbortError only", () => {
  assert.equal(isUserCancelError(new DOMException("cancelled", "NotAllowedError")), true);
  assert.equal(isUserCancelError(new DOMException("aborted", "AbortError")), true);
  assert.equal(isUserCancelError(new DOMException("invalid", "InvalidStateError")), false);
  assert.equal(isUserCancelError(new Error("network")), false);
  assert.equal(isUserCancelError(null), false);
});
