import { describe, expect, it } from "vitest";
import { decodePairingUrlBase64, encodePairingUrl, encodeQrMatrix } from "./qrSvg";

interface DecodeSpec {
  version: number;
  size: number;
  g1Blocks: number;
  g1Data: number;
  g2Blocks: number;
  g2Data: number;
  ecPerBlock: number;
  alignment: readonly number[];
}

const DECODE_SPECS: Readonly<Record<number, DecodeSpec>> = {
  11: { version: 11, size: 61, g1Blocks: 1, g1Data: 50, g2Blocks: 4, g2Data: 51, ecPerBlock: 30, alignment: [6, 30, 54] },
  14: { version: 14, size: 73, g1Blocks: 4, g1Data: 40, g2Blocks: 5, g2Data: 41, ecPerBlock: 24, alignment: [6, 26, 46, 66] },
};

function hasFinder(matrix: boolean[][], top: number, left: number): boolean {
  for (let r = 0; r < 7; r++) {
    for (let c = 0; c < 7; c++) {
      const expected =
        r === 0 || r === 6 || c === 0 || c === 6 || (r >= 2 && r <= 4 && c >= 2 && c <= 4);
      if (matrix[top + r][left + c] !== expected) return false;
    }
  }
  return true;
}

function hasAlignment(matrix: boolean[][], rCenter: number, cCenter: number): boolean {
  for (let dr = -2; dr <= 2; dr++) {
    for (let dc = -2; dc <= 2; dc++) {
      const expected = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
      if (matrix[rCenter + dr][cCenter + dc] !== expected) return false;
    }
  }
  return true;
}

function unmaskBit(mask: number, r: number, c: number, raw: boolean): boolean {
  let flip = false;
  switch (mask) {
    case 0: flip = (r + c) % 2 === 0; break;
    case 1: flip = r % 2 === 0; break;
    case 2: flip = c % 3 === 0; break;
    case 3: flip = (r + c) % 3 === 0; break;
    case 4: flip = (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0; break;
    case 5: flip = ((r * c) % 2) + ((r * c) % 3) === 0; break;
    case 6: flip = (((r * c) % 2) + ((r * c) % 3)) % 2 === 0; break;
    default: flip = (((r + c) % 2) + ((r * c) % 3)) % 2 === 0; break;
  }
  return flip ? !raw : raw;
}

function decodeQrMatrixEndToEnd(matrix: boolean[][], spec: DecodeSpec): string {
  const n = spec.size;
  expect(matrix.length).toBe(n);

  // Build reserved mask independently from encoder.
  const reserved = Array.from({ length: n }, () => Array<boolean>(n).fill(false));
  const markRect = (r0: number, c0: number, h: number, w: number) => {
    for (let r = Math.max(0, r0); r < Math.min(n, r0 + h); r++) {
      for (let c = Math.max(0, c0); c < Math.min(n, c0 + w); c++) {
        reserved[r][c] = true;
      }
    }
  };
  markRect(0, 0, 9, 9);
  markRect(0, n - 8, 9, 8);
  markRect(n - 8, 0, 8, 9);
  for (let i = 0; i < n; i++) {
    reserved[6][i] = true;
    reserved[i][6] = true;
  }
  for (const rc of spec.alignment) {
    for (const cc of spec.alignment) {
      if ((rc < 9 && cc < 9) || (rc < 9 && cc >= n - 8) || (rc >= n - 8 && cc < 9)) continue;
      markRect(rc - 2, cc - 2, 5, 5);
    }
  }
  if (spec.version >= 7) {
    markRect(0, n - 11, 6, 3);
    markRect(n - 11, 0, 3, 6);
  }

  // Read top-left format info and recover EC-M (00) + mask (0..7).
  let fmt = 0;
  for (let i = 0; i <= 5; i++) fmt = (fmt << 1) | (matrix[8][i] ? 1 : 0);
  fmt = (fmt << 1) | (matrix[8][7] ? 1 : 0);
  fmt = (fmt << 1) | (matrix[8][8] ? 1 : 0);
  fmt = (fmt << 1) | (matrix[7][8] ? 1 : 0);
  for (let i = 9; i < 15; i++) fmt = (fmt << 1) | (matrix[14 - i][8] ? 1 : 0);
  const unmaskedFmt = fmt ^ 0x5412;
  const ecAndMask = unmaskedFmt >>> 10;
  expect(ecAndMask >>> 3).toBe(0); // EC Level M
  const mask = ecAndMask & 0b111;

  // Read raw bits in ISO/IEC 18004 zigzag order.
  const bits: boolean[] = [];
  let upward = true;
  for (let rightCol = n - 1; rightCol > 0; rightCol -= 2) {
    if (rightCol === 6) rightCol -= 1;
    for (let i = 0; i < n; i++) {
      const r = upward ? n - 1 - i : i;
      for (let off = 0; off < 2; off++) {
        const c = rightCol - off;
        if (reserved[r][c]) continue;
        bits.push(unmaskBit(mask, r, c, matrix[r][c]));
      }
    }
    upward = !upward;
  }

  const totalDataCw = spec.g1Blocks * spec.g1Data + spec.g2Blocks * spec.g2Data;
  const interleaved: number[] = [];
  for (let i = 0; i < totalDataCw; i++) {
    let cw = 0;
    for (let b = 0; b < 8; b++) cw = (cw << 1) | (bits[i * 8 + b] ? 1 : 0);
    interleaved.push(cw);
  }

  // De-interleave data blocks.
  const totalBlocks = spec.g1Blocks + spec.g2Blocks;
  const blocks: number[][] = Array.from({ length: totalBlocks }, () => []);
  const maxDataLen = Math.max(spec.g1Data, spec.g2Data);
  let idx = 0;
  for (let i = 0; i < maxDataLen; i++) {
    for (let b = 0; b < totalBlocks; b++) {
      const cap = b < spec.g1Blocks ? spec.g1Data : spec.g2Data;
      if (i < cap) {
        blocks[b].push(interleaved[idx++]);
      }
    }
  }
  const streamBytes = blocks.flat();
  const streamBits: number[] = [];
  for (const byte of streamBytes) {
    for (let b = 7; b >= 0; b--) streamBits.push((byte >>> b) & 1);
  }
  const readBits = (pos: { v: number }, len: number) => {
    let out = 0;
    for (let i = 0; i < len; i++) out = (out << 1) | streamBits[pos.v++];
    return out;
  };
  const pos = { v: 0 };
  const mode = readBits(pos, 4);
  expect(mode).toBe(0b0100); // Byte mode
  const countBits = spec.version <= 9 ? 8 : 16;
  const byteLen = readBits(pos, countBits);
  const out = new Uint8Array(byteLen);
  for (let i = 0; i < byteLen; i++) out[i] = readBits(pos, 8);
  return new TextDecoder().decode(out);
}

describe("pure-TS QR SVG encoder", () => {
  it("encodes and decodes a realistic ~220-byte seraph://pair#v=1&data=... link with all V11 alignment patterns", () => {
    const payload = {
      origin: "https://jupyter.tailc2cf6a.ts.net",
      pairing_id: "pairing-0123456789abcdef0123456789abcdef",
      credential: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk012345",
    };
    const url = encodePairingUrl(payload);
    expect(url.startsWith("seraph://pair#v=1&data=")).toBe(true);
    expect(JSON.parse(decodePairingUrlBase64(url))).toEqual(payload);

    const matrix = encodeQrMatrix(url);
    const n = matrix.length;
    expect(n).toBe(61); // Version 11
    expect(matrix[0].length).toBe(n);
    expect(hasFinder(matrix, 0, 0)).toBe(true);
    expect(hasFinder(matrix, 0, n - 7)).toBe(true);
    expect(hasFinder(matrix, n - 7, 0)).toBe(true);

    // Every non-finder alignment pattern — including (6, 30) and (30, 6) — must exist.
    const spec = DECODE_SPECS[11];
    for (const rc of spec.alignment) {
      for (const cc of spec.alignment) {
        if ((rc < 9 && cc < 9) || (rc < 9 && cc >= n - 8) || (rc >= n - 8 && cc < 9)) continue;
        expect(hasAlignment(matrix, rc, cc), `missing alignment at (${rc},${cc})`).toBe(true);
      }
    }

    // ISO/IEC 18004 Figure 25: bottom-left format strip mirrors top-left.
    for (let i = 0; i < 6; i++) {
      expect(matrix[n - 1 - i][8]).toBe(matrix[8][i]);
    }
    expect(matrix[n - 7][8]).toBe(matrix[8][7]);
    expect(matrix[n - 8][8]).toBe(true);

    // Full end-to-end decode back to exact pairing URL.
    expect(decodeQrMatrixEndToEnd(matrix, spec)).toBe(url);
  });

  it("encodes and decodes a 360-byte pairing URL cleanly (Version 14)", () => {
    const big = `seraph://pair#v=1&data=${"A".repeat(337)}`;
    expect(big.length).toBe(360);
    const matrix = encodeQrMatrix(big);
    const spec = DECODE_SPECS[14];
    expect(matrix.length).toBe(spec.size);
    for (const rc of spec.alignment) {
      for (const cc of spec.alignment) {
        if ((rc < 9 && cc < 9) || (rc < 9 && cc >= spec.size - 8) || (rc >= spec.size - 8 && cc < 9)) continue;
        expect(hasAlignment(matrix, rc, cc), `missing alignment at (${rc},${cc})`).toBe(true);
      }
    }
    expect(decodeQrMatrixEndToEnd(matrix, spec)).toBe(big);
  });

  it("rejects oversized payloads cleanly", () => {
    expect(() => encodeQrMatrix("x".repeat(480))).toThrow(/too large/i);
  });
});
