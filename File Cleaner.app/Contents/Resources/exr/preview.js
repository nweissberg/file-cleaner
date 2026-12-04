// Dependencies used by the parsing path of Three.js EXRLoader.
const DataTextureLoader = class {};
const FloatType = 1015, HalfFloatType = 1016, LinearFilter = 1006;
const RedFormat = 1028, RGFormat = 1030, RGBAFormat = 1023;
const LinearSRGBColorSpace = 'srgb-linear';
const { unzlibSync } = fflate;
const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
const warn = () => {};

// A bare JavaScriptCore context has no Web API TextDecoder.
if (typeof globalThis.TextDecoder === 'undefined') {
    globalThis.TextDecoder = class {
        decode(bytes) { return fflate.strFromU8(bytes); }
    };
}
if (typeof globalThis.console === 'undefined') {
    globalThis.console = { warn, error: warn };
}

function previewChannelPrefix(channels) {
    const layers = new Map();
    for (const { name } of channels) {
        const split = name.lastIndexOf('.') + 1;
        const prefix = name.slice(0, split);
        if (!layers.has(prefix)) layers.set(prefix, new Set());
        layers.get(prefix).add(name.slice(split));
    }

    const hasRGB = (layer) => layer?.has('R') && layer.has('G') && layer.has('B');
    const root = layers.get('');
    if (hasRGB(root) || root?.has('Y')) return '';

    let firstRGB;
    for (const [prefix, layer] of layers) {
        if (!hasRGB(layer)) continue;
        if (/(^|\.)combined\.$/i.test(prefix)) return prefix;
        firstRGB ??= prefix;
    }
    if (firstRGB !== undefined) return firstRGB;
    for (const [prefix, layer] of layers) {
        if (layer.has('Y')) return prefix;
    }
    return '';
}

function toSRGB(value) {
    value = clamp(value, 0, 1);
    return 255 * (value <= 0.0031308 ? 12.92 * value : 1.055 * value ** (1 / 2.4) - 0.055);
}

function makePreview(buffer, maxDimension) {
    const image = new EXRLoader().setDataType(FloatType).parse(buffer);
    const scale = Math.min(1, maxDimension / Math.max(image.width, image.height));
    const width = Math.max(1, Math.round(image.width * scale));
    const height = Math.max(1, Math.round(image.height * scale));
    const output = new ArrayBuffer(8 + width * height * 4);
    const header = new DataView(output);
    header.setUint32(0, width);
    header.setUint32(4, height);
    const pixels = new Uint8ClampedArray(output, 8);

    for (let y = 0; y < height; y++) {
        // The loader orders its texture rows bottom to top.
        const sourceY = image.height - 1 - Math.floor((y + 0.5) * image.height / height);
        for (let x = 0; x < width; x++) {
            const sourceX = Math.floor((x + 0.5) * image.width / width);
            const source = (sourceY * image.width + sourceX) * 4;
            const target = (y * width + x) * 4;
            const alpha = clamp(image.data[source + 3], 0, 1);
            if (alpha > 0) {
                // EXR stores associated alpha. PNG stores straight alpha.
                pixels[target] = toSRGB(image.data[source] / alpha);
                pixels[target + 1] = toSRGB(image.data[source + 1] / alpha);
                pixels[target + 2] = toSRGB(image.data[source + 2] / alpha);
                pixels[target + 3] = alpha * 255;
            }
        }
    }
    return output;
}
