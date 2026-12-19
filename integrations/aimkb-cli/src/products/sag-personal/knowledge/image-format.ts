// Container checks only. Never inflate pixels or allocate based on image dimensions.
const crcTable = Uint32Array.from({ length: 256 }, (_, n) => {
  for (let i = 0; i < 8; i++) n = (n >>> 1) ^ ((n & 1) ? 0xedb88320 : 0);
  return n;
});

function png(b: Buffer): boolean {
  if (b.toString("hex", 0, 8) !== "89504e470d0a1a0a") return false;
  let bytes = 0, palette = false;
  for (let i = 8; i + 12 <= b.length;) {
    const size = b.readUInt32BE(i), end = i + 8 + size;
    const type = b.toString("latin1", i + 4, i + 8);
    if (end + 4 > b.length || (i === 8) !== (type === "IHDR")) return false;
    let crc = 0xffffffff;
    for (let j = i + 4; j < end; j++) crc = crcTable[(crc ^ b[j]) & 255] ^ (crc >>> 8);
    if ((~crc >>> 0) !== b.readUInt32BE(end)) return false;
    if (type === "IHDR") {
      const depths = [[1, 2, 4, 8, 16], [], [8, 16], [1, 2, 4, 8], [8, 16], [], [8, 16]];
      if (size !== 13 || b.readInt32BE(16) <= 0 || b.readInt32BE(20) <= 0
        || !depths[b[25]]?.includes(b[24]) || b[26] || b[27] || b[28] > 1) return false;
    } else if (type === "PLTE") {
      if (palette || bytes || !size || size > 768 || size % 3) return false;
      palette = true;
    } else if (type === "IDAT") {
      if (b[25] === 3 && !palette) return false;
      bytes += size;
    } else if (type === "IEND") {
      return size === 0 && bytes >= 8 && end + 4 === b.length;
    } else if (!/^[a-z][a-zA-Z]{3}$/.test(type)) return false;
    i = end + 4;
  }
  return false;
}

function jpeg(b: Buffer): boolean {
  if (b.readUInt16BE(0) !== 0xffd8) return false;
  let frame = false, scan = false, payload = false;
  for (let i = 2; i < b.length;) {
    if (scan) {
      const marker = b.indexOf(0xff, i);
      if (marker < 0) return false;
      if (marker > i) payload = true;
      i = marker;
    }
    if (b[i++] !== 0xff) return false;
    while (b[i] === 0xff) i++;
    const code = b[i++];
    // Entropy-coded scans can contain escaped FF bytes and restart markers.
    if (scan && (code === 0 || (code >= 0xd0 && code <= 0xd7))) continue;
    if (code === 0xd9) return payload && i === b.length;
    if (code < 0xc0 || (code >= 0xd0 && code <= 0xd8)) return false;
    const size = b.readUInt16BE(i);
    if (size < 2 || i + size > b.length) return false;
    scan = code === 0xda;
    if (code <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(code)) {
      if (!b.readUInt16BE(i + 3) || !b.readUInt16BE(i + 5)
        || !b[i + 7] || size !== 8 + 3 * b[i + 7]) return false;
      frame = true;
    } else if (scan && (!frame || !b[i + 2] || size !== 6 + 2 * b[i + 2])) return false;
    i += size;
  }
  return false;
}

function gif(b: Buffer): boolean {
  if (!/^GIF8[79]a$/.test(b.toString("latin1", 0, 6))) return false;
  const width = b.readUInt16LE(6), height = b.readUInt16LE(8);
  if (!width || !height) return false;
  const palette = (flags: number) => flags & 128 ? 6 << (flags & 7) : 0;
  let frame = false;
  for (let i = 13 + palette(b[10]); i < b.length;) {
    const kind = b[i++];
    if (kind === 0x3b) return frame && i === b.length;
    if (kind === 0x21) i++; // Extension label, followed by data sub-blocks.
    else if (kind === 0x2c) {
      const w = b.readUInt16LE(i + 4), h = b.readUInt16LE(i + 6);
      if (!w || !h || w + b.readUInt16LE(i) > width || h + b.readUInt16LE(i + 2) > height) return false;
      i += 9 + palette(b[i + 8]);
      const lzw = b[i++];
      if (lzw < 2 || lzw > 8 || !b[i]) return false;
      frame = true;
    } else return false;
    while (b[i]) i += 1 + b[i];
    if (b[i++] !== 0) return false;
  }
  return false;
}

function webpChunks(b: Buffer, i: number, end: number, width = 0, height = 0): boolean {
  const nested = i !== 12;
  let animated = false, animationHeader = false, image = false;
  while (i + 8 <= end) {
    const type = b.toString("latin1", i, i + 4), size = b.readUInt32LE(i + 4);
    const p = i + 8, next = p + size + (size & 1);
    if (next > end || ((size & 1) && b[next - 1])) return false;
    if (type === "VP8X") {
      if (i !== 12 || size !== 10 || (b[p] & 0xc1) || b.readUIntLE(p + 1, 3)) return false;
      animated = !!(b[p] & 2);
      width = 1 + b.readUIntLE(p + 4, 3);
      height = 1 + b.readUIntLE(p + 7, 3);
      if (width * height > 0xffffffff) return false;
    } else if (type === "ANIM") {
      if (!animated || animationHeader || size !== 6) return false;
      animationHeader = true;
    } else if (type === "ANMF") {
      if (!animationHeader || nested || size < 16) return false;
      const w = 1 + b.readUIntLE(p + 6, 3), h = 1 + b.readUIntLE(p + 9, 3);
      if (2 * b.readUIntLE(p, 3) + w > width || 2 * b.readUIntLE(p + 3, 3) + h > height
        || !webpChunks(b, p + 16, p + size, w, h)) return false;
      image = true;
    } else if (type === "VP8 " || type === "VP8L") {
      if (animated || image) return false;
      let w: number, h: number;
      if (type === "VP8 ") {
        if (size <= 10 || (b[p] & 1) || b.readUIntBE(p + 3, 3) !== 0x9d012a
          || (b.readUIntLE(p, 3) >>> 5) > size - 10) return false;
        w = b.readUInt16LE(p + 6) & 0x3fff;
        h = b.readUInt16LE(p + 8) & 0x3fff;
      } else {
        if (size <= 5 || b[p] !== 0x2f || b[p + 4] >> 5) return false;
        const bits = b.readUInt32LE(p + 1);
        w = 1 + (bits & 0x3fff);
        h = 1 + ((bits >>> 14) & 0x3fff);
      }
      if (!w || !h || (width && (w !== width || h !== height))) return false;
      image = true;
    } else if (i === 12) return false;
    i = next;
  }
  return image && i === end;
}

export function isValidImage(data: Buffer, mediaType: string): boolean {
  try {
    switch (mediaType) {
      case "image/png": return png(data);
      case "image/jpeg": return jpeg(data);
      case "image/gif": return gif(data);
      case "image/webp": return data.toString("latin1", 0, 4) === "RIFF"
        && data.readUInt32LE(4) === data.length - 8 && data.toString("latin1", 8, 12) === "WEBP"
        && webpChunks(data, 12, data.length);
      default: return false;
    }
  } catch {
    return false; // Includes out-of-bounds reads on truncated headers.
  }
}
