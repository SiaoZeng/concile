import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import esbuild from 'esbuild';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const distDir = path.join(__dirname, 'dist');
fs.mkdirSync(distDir, { recursive: true });

/**
 * Strip 38 unused zod/v4/locales/* dictionaries (~145 KiB minified) by aliasing
 * all non-English locale modules to `./en.js`. Every locale export stays valid
 * at runtime while only `en.js` is bundled once.
 */
const stripUnusedZodLocalesPlugin = {
  name: 'strip-unused-zod-locales',
  setup(build) {
    build.onLoad({ filter: /zod[\\/]v4[\\/]locales[\\/][^\\/]+\.js$/ }, (args) => {
      const base = path.basename(args.path);
      if (base === 'en.js' || base === 'index.js') return null;
      return {
        contents: 'export { default } from "./en.js";',
        loader: 'js',
      };
    });
  },
};

const jsResult = await esbuild.build({
  entryPoints: [path.join(__dirname, 'src', 'main.ts')],
  bundle: true,
  minify: true,
  format: 'iife',
  target: ['es2022'],
  plugins: [stripUnusedZodLocalesPlugin],
  write: false,
});

const jsCode = jsResult.outputFiles[0].text.replace(/<\/script/gi, '<\\/script');
const rawCss = fs.readFileSync(path.join(__dirname, 'src', 'styles.css'), 'utf8');
const cssResult = await esbuild.transform(rawCss, { loader: 'css', minify: true });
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

const outFile = path.join(distDir, 'concile.html');
fs.writeFileSync(outFile, html, 'utf8');
const kb = (Buffer.byteLength(html, 'utf8') / 1024).toFixed(1);
console.log(`Built ${outFile} (${kb} KiB)`);
