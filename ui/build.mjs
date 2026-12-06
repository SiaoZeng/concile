import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import esbuild from 'esbuild';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const katexPkgDir = path.join(__dirname, 'node_modules', 'katex');

/**
 * Compact `katex/src/fontMetricsData.js` (~94 KiB) to a glyph-presence table
 * (~3 KiB). In MathML-only mode (`output: "mathml"`), KaTeX uses
 * `fontMetricsData` in exactly two places:
 * 1. `buildMathML.ts`: `if (getCharacterMetrics(text, fontName, mode))` (boolean glyph existence).
 * 2. `macros.ts`: `Main-Regular[65][1]` ('A') and `Main-Regular[84][1]` ('T') for `\LaTeX`.
 */
async function buildCompactFontMetricsSource(metricsFilePath) {
  const mod = await import(pathToFileURL(metricsFilePath).href);
  const raw = mod.default || mod;
  const rangesByFont = {};
  const exactOverrides = {};

  for (const [fontName, glyphs] of Object.entries(raw)) {
    const codes = Object.keys(glyphs)
      .map((k) => Number(k))
      .filter((n) => Number.isFinite(n))
      .sort((a, b) => a - b);

    const ranges = [];
    let i = 0;
    while (i < codes.length) {
      const start = codes[i];
      let end = start;
      while (i + 1 < codes.length && codes[i + 1] === end + 1) {
        i += 1;
        end = codes[i];
      }
      ranges.push(start === end ? start : [start, end]);
      i += 1;
    }
    rangesByFont[fontName] = ranges;
  }

  // Preserve exact tuples required by `\LaTeX` macro (`macros.ts`).
  if (raw['Main-Regular']) {
    exactOverrides['Main-Regular'] = {
      65: raw['Main-Regular']['65'],
      84: raw['Main-Regular']['84'],
    };
  }

  return [
    'const Z = [0, 0, 0, 0, 0];',
    `const R = ${JSON.stringify(rangesByFont)};`,
    `const O = ${JSON.stringify(exactOverrides)};`,
    'const M = {};',
    'for (const f in R) {',
    '  const t = {};',
    '  for (const item of R[f]) {',
    '    if (Array.isArray(item)) {',
    '      for (let c = item[0]; c <= item[1]; c++) t[c] = Z;',
    '    } else {',
    '      t[item] = Z;',
    '    }',
    '  }',
    '  if (O[f]) Object.assign(t, O[f]);',
    '  M[f] = t;',
    '}',
    'export default M;',
  ].join('\n');
}

/**
 * MathML-only KaTeX esbuild plugin:
 * Concile renders LaTeX exclusively via `katex.renderToString(expr, { output: "mathml", ... })`
 * (zero external fonts, 100% CSP `default-src 'none'` compatible).
 * Building from KaTeX's TypeScript source lets us omit HTML-only layout tables
 * (`buildHTML.ts`, `svgGeometry.ts`, `delimiter.ts`) and compact `fontMetricsData.js`
 * with byte-for-byte identical MathML output.
 */
export function createKatexMathmlOnlyPlugin(katexDir = katexPkgDir) {
  const katexSrcDir = path.join(katexDir, 'src');
  return {
    name: 'katex-mathml-only',
    setup(build) {
      build.onResolve({ filter: /^katex$/ }, () => ({
        path: 'katex-mathml-entry',
        namespace: 'katex-mathml',
      }));

      build.onLoad({ filter: /^katex-mathml-entry$/, namespace: 'katex-mathml' }, () => ({
        resolveDir: katexSrcDir,
        loader: 'ts',
        contents: `
          import ParseError from "./ParseError";
          import Settings from "./Settings";
          import Options from "./Options";
          import Style from "./Style";
          import parseTree from "./parseTree";
          import buildMathML from "./buildMathML";
          import { makeSpan } from "./buildCommon";
          import { SymbolNode } from "./domTree";

          function renderError(error: unknown, expression: string, settings: Settings) {
            if (settings.throwOnError || !(error instanceof ParseError)) {
              throw error;
            }
            const node = makeSpan(["katex-error"], [new SymbolNode(expression)]);
            node.setAttribute("title", error.toString());
            node.setAttribute("style", "color:" + settings.errorColor);
            return node;
          }

          function renderToString(expression: string, options?: Record<string, any>): string {
            const settings = new Settings(options);
            try {
              const tree = parseTree(expression, settings);
              const opts = new Options({
                style: settings.displayMode ? Style.DISPLAY : Style.TEXT,
                maxSize: settings.maxSize,
                minRuleThickness: settings.minRuleThickness,
              });
              return buildMathML(tree, expression, opts, settings.displayMode, true).toMarkup();
            } catch (error) {
              return renderError(error, expression, settings).toMarkup();
            }
          }

          export { ParseError, renderToString };
          export default { ParseError, renderToString };
        `,
      }));

      build.onLoad({ filter: /katex[\\/]src[\\/]buildHTML\.ts$/ }, () => ({
        loader: 'js',
        contents: 'export const buildExpression = () => []; export const getTypeOfDomTree = () => null; export const makeNullDelimiter = () => null; export const buildGroup = () => null; export default function buildHTML() { return null; }',
      }));

      build.onLoad({ filter: /katex[\\/]src[\\/]svgGeometry\.ts$/ }, () => ({
        loader: 'js',
        contents: 'export const phasePath = () => ""; export const sqrtPath = () => ""; export const innerPath = () => ""; export const path = {}; export const tallDelim = () => "";',
      }));

      build.onLoad({ filter: /katex[\\/]src[\\/]delimiter\.ts$/ }, () => ({
        loader: 'js',
        contents: 'export const sizeToMaxHeight = [0, 1.2, 1.8, 2.4, 3.0]; export const makeSqrtImage = () => ({ span: null, ruleWidth: 0, advanceWidth: 0 }); export const makeSizedDelim = () => null; export const makeCustomSizedDelim = () => null; export const makeLeftRightDelim = () => null; export default { sizeToMaxHeight, makeSqrtImage, makeSizedDelim, makeCustomSizedDelim, makeLeftRightDelim };',
      }));

      build.onLoad({ filter: /katex[\\/]src[\\/]stretchy\.ts$/ }, (args) => {
        const src = fs.readFileSync(args.path, 'utf8');
        const cut = src.indexOf('export const stretchySvg');
        if (cut === -1) return null;
        // Keep upstream `stretchyCodePoint` + `stretchyMathML` verbatim; omit HTML-only SVG builders.
        const mathmlHead = src.slice(0, cut).replace(/const katexImagesData[\s\S]*$/, '');
        return {
          loader: 'ts',
          resolveDir: path.dirname(args.path),
          contents: `${mathmlHead}\nexport const stretchySvg = (): any => null;\nexport const stretchyEnclose = (): any => null;\n`,
        };
      });

      build.onLoad({ filter: /katex[\\/]src[\\/]fontMetricsData\.js$/ }, async (args) => ({
        loader: 'js',
        contents: await buildCompactFontMetricsSource(args.path),
      }));
    },
  };
}

/**
 * Deduplicates the 3x-repeated i18n message key names (`EN`, `ZH_TW`, `DE`) in the
 * built single-file bundle without altering `ui/src/i18n.ts` readability or runtime behavior.
 */
export function createCompactI18nPlugin() {
  return {
    name: 'compact-i18n-keys',
    setup(build) {
      build.onLoad({ filter: /[\\/]src[\\/]i18n\.ts$/ }, async (args) => {
        const src = fs.readFileSync(args.path, 'utf8');
        const start = src.indexOf('const EN = {');
        const endMarker = 'const CATALOGS: Record<Locale, Record<MessageKey, string>> = {';
        const endIdx = src.indexOf(endMarker);
        if (start === -1 || endIdx === -1) throw new Error('i18n compaction markers not found in src/i18n.ts');
        const closeIdx = src.indexOf('};', endIdx);
        if (closeIdx === -1) throw new Error('i18n compaction end marker not found in src/i18n.ts');
        const blockTs = src.slice(start, closeIdx + 2);
        const js = (await esbuild.transform(blockTs, { loader: 'ts', target: 'es2022' })).code;
        const { EN, ZH_TW, DE } = new Function(`${js}; return { EN, ZH_TW, DE };`)();
        const keys = Object.keys(EN);
        for (const [name, tbl] of [['ZH_TW', ZH_TW], ['DE', DE]]) {
          for (const k of keys) {
            if (!(k in tbl)) throw new Error(`Missing i18n key ${k} in ${name}`);
          }
        }
        const compact = [
          `const _K = ${JSON.stringify(keys)};`,
          `const _mk = (v: string[]) => Object.fromEntries(_K.map((k, i) => [k, v[i]])) as Record<string, string>;`,
          `const EN = _mk(${JSON.stringify(keys.map((k) => EN[k]))});`,
          `export type MessageKey = string;`,
          `const ZH_TW = _mk(${JSON.stringify(keys.map((k) => ZH_TW[k]))});`,
          `const DE = _mk(${JSON.stringify(keys.map((k) => DE[k]))});`,
          `const CATALOGS: Record<Locale, Record<string, string>> = { en: EN, 'zh-TW': ZH_TW, de: DE };`,
        ].join('\n');
        return {
          contents: src.slice(0, start) + compact + src.slice(closeIdx + 2),
          loader: 'ts',
          resolveDir: path.dirname(args.path),
        };
      });
    },
  };
}

/** Single source of truth for the release version: `concile/__init__.py::__version__`. */
export function readConcileVersion(repoRoot = path.join(__dirname, '..')) {
  const src = fs.readFileSync(path.join(repoRoot, 'concile', '__init__.py'), 'utf8');
  const m = src.match(/^__version__\s*=\s*["']([^"']+)["']/m);
  if (!m) throw new Error('Unable to read __version__ from concile/__init__.py');
  return m[1];
}

/** Bundle components with their own budget in `ui/budget.json` (`components`). */
export const BUNDLE_COMPONENTS = ['katex', 'marked', 'i18n', 'app', 'css'];

/** Attributes one bundled input (esbuild metafile key) to a JS bundle component. */
export function bundleComponentOf(inputPath) {
  const p = inputPath.split('\\').join('/');
  if (p.includes('node_modules/katex/') || p.startsWith('katex-mathml:')) return 'katex';
  if (p.includes('node_modules/marked/')) return 'marked';
  if (!p.includes('node_modules/') && p.endsWith('src/i18n.ts')) return 'i18n';
  return 'app';
}

/** Reads and validates `ui/budget.json`; a malformed budget fails the build instead of disabling the check. */
export function readBundleBudget(budgetFile = path.join(__dirname, 'budget.json')) {
  const budget = JSON.parse(fs.readFileSync(budgetFile, 'utf8'));
  const isLimit = (n) => Number.isSafeInteger(n) && n > 0;
  if (!isLimit(budget.maxBundleBytes)) throw new Error('ui/budget.json: maxBundleBytes must be a positive integer');
  const components = budget.components;
  if (!components || typeof components !== 'object' || Array.isArray(components)) {
    throw new Error('ui/budget.json: components must be an object');
  }
  const names = Object.keys(components).sort();
  if (names.join(',') !== [...BUNDLE_COMPONENTS].sort().join(',')) {
    throw new Error(`ui/budget.json: components must be exactly ${BUNDLE_COMPONENTS.join(', ')} (got ${names.join(', ')})`);
  }
  for (const name of names) {
    if (!isLimit(components[name])) throw new Error(`ui/budget.json: components.${name} must be a positive integer`);
  }
  return { maxBundleBytes: budget.maxBundleBytes, components: { ...components } };
}

/** Measures the built bundle: total HTML bytes and the per-component share of the minified JS/CSS. */
export function measureBundle({ html, cssCode, metafile }) {
  const outputs = Object.values(metafile.outputs);
  if (outputs.length !== 1) throw new Error(`Expected exactly one esbuild output, got ${outputs.length}`);
  const components = Object.fromEntries(BUNDLE_COMPONENTS.map((name) => [name, 0]));
  components.css = Buffer.byteLength(cssCode, 'utf8');
  for (const [input, info] of Object.entries(outputs[0].inputs)) {
    components[bundleComponentOf(input)] += info.bytesInOutput;
  }
  return { totalBytes: Buffer.byteLength(html, 'utf8'), components };
}

/** Lists budget violations; empty when the total is below `maxBundleBytes` and every component is within its limit. */
export function bundleBudgetViolations(sizes, budget) {
  const violations = [];
  if (sizes.totalBytes >= budget.maxBundleBytes) {
    violations.push(`UI bundle ${sizes.totalBytes} B exceeds ui/budget.json maxBundleBytes=${budget.maxBundleBytes}`);
  }
  for (const name of BUNDLE_COMPONENTS) {
    const bytes = sizes.components[name];
    const limit = budget.components[name];
    if (bytes > limit) violations.push(`UI bundle component ${name} ${bytes} B exceeds ui/budget.json components.${name}=${limit}`);
  }
  return violations;
}

export async function buildUi({ write = true } = {}) {
  const distDir = path.join(__dirname, 'dist');
  if (write) fs.mkdirSync(distDir, { recursive: true });

  const jsResult = await esbuild.build({
    entryPoints: [path.join(__dirname, 'src', 'main.ts')],
    bundle: true,
    minify: true,
    charset: 'utf8',
    format: 'iife',
    target: ['es2022'],
    plugins: [createKatexMathmlOnlyPlugin(), createCompactI18nPlugin()],
    define: { __CONCILE_VERSION__: JSON.stringify(readConcileVersion()) },
    metafile: true,
    write: false,
  });

  const jsCode = jsResult.outputFiles[0].text.replace(/<\/script/gi, '<\\/script');
  const rawCss = fs.readFileSync(path.join(__dirname, 'src', 'styles.css'), 'utf8');
  const cssResult = await esbuild.transform(rawCss, { loader: 'css', minify: true, charset: 'utf8' });
  const cssCode = cssResult.code.replace(/<\/style/gi, '<\\/style');

  const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Concile</title>
<style>${cssCode}</style>
</head>
<body>
<div id="app"></div>
<script>${jsCode}</script>
</body>
</html>
`;

  const sizes = measureBundle({ html, cssCode, metafile: jsResult.metafile });
  const violations = bundleBudgetViolations(sizes, readBundleBudget());
  if (violations.length) throw new Error(violations.join('\n'));

  if (write) {
    const outFile = path.join(distDir, 'concile.html');
    fs.writeFileSync(outFile, html, 'utf8');
    const kib = (bytes) => (bytes / 1024).toFixed(1);
    const parts = BUNDLE_COMPONENTS.map((name) => `${name} ${kib(sizes.components[name])}`).join(', ');
    console.log(`Built ${outFile} (${kib(sizes.totalBytes)} KiB; ${parts} KiB)`);
  }
  return { html, jsCode, cssCode, metafile: jsResult.metafile, sizes };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await buildUi({ write: true });
}
