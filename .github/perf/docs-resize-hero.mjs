import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';

const requireSite = createRequire(resolve('package.json'));
const requireNext = createRequire(requireSite.resolve('next/package.json'));
const sharp = requireNext('sharp');
const originalPath = 'public/illustrations/hero-isoB-0.webp';
const original = await readFile(originalPath);
const digest = (input) => createHash('sha256').update(input).digest('hex');
const expectedOriginal = '59afe4fb9940a580cff8195e093f8add1d28de027986efc430baa2880ee255f4';
if (digest(original) !== expectedOriginal || sharp.versions.sharp !== '0.35.5') {
  throw new Error('Expected pinned original and locked Sharp encoder');
}
const metadata = await sharp(original).metadata();
if (metadata.width !== 2912 || metadata.height !== 1632) {
  throw new Error('Unexpected original hero geometry');
}

for (const [width, height, sizeLimit] of [[546, 306, 150000], [1092, 612, 430000]]) {
  const { data: pixels, info } = await sharp(original)
    .resize(width, height, { fit: 'fill', kernel: 'lanczos3' })
    .removeAlpha()
    .raw()
    .toBuffer({ resolveWithObject: true });
  const encoder = sharp(pixels, { raw: { width, height, channels: info.channels } });
  if (metadata.xmpAsString) {
    encoder.withXmp(metadata.xmpAsString);
  }
  const output = await encoder.webp({ lossless: true, effort: 4 }).toBuffer();
  const { data: decoded, info: decodedInfo } = await sharp(output).raw().toBuffer({ resolveWithObject: true });
  if (!decoded.equals(pixels) || decodedInfo.width !== width || decodedInfo.height !== height ||
      output.length > sizeLimit) {
    throw new Error('Responsive hero exceeded its byte/geometry/RGB parity bound');
  }
  const path = 'public/illustrations/hero-isoB-0-' + width + '.webp';
  await writeFile(path, output, { flag: 'wx' });
  console.log('HERO-ASSET ' + JSON.stringify({ path, width, height, bytes: output.length, sha256: digest(output) }));
}
console.log('Deterministic encoder: Sharp ' + JSON.stringify(sharp.versions) + ', Lanczos3, lossless WebP effort 4');
