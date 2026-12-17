# Provider icons

`providers.webp` is an offline strip of seven 44 × 44 pixel icons for the
22px provider marks. Keep the order in sync with `src/visual.ts`. The strip
is embedded once by `build.mjs`. No icon request is sent to a provider.
The product marks belong to their respective owners and identify the
corresponding integrations. Review the applicable brand terms before distribution.

| Index | Source |
| --- | --- |
| 0 | [Google Antigravity](https://antigravity.google/favicon.svg) |
| 1 | OpenAI desktop application bundle, Resources/icon-codex-light.png |
| 2 | [Claude](https://claude.com/icon.svg) |
| 3 | [Nous Research, Hermes Agent](https://web-assets.nousresearch.com/marketing/6fcc818d31ef91b75e86c286a7868bbb9314551d/assets/hermes-agent/icon.png) |
| 4 | [Pi](https://pi.dev/favicon.svg) |
| 5 | [OpenCode light square](https://opencode.ai/brand/files/opencode-logo-light-square.svg) |
| 6 | [Agent Client Protocol](https://agentclientprotocol.com/mintlify-assets/_mintlify/favicons/zed-685ed6d6/FRQhP3nE5XCe1eY2/_generated/favicon/favicon-32x32.png) |

To regenerate, render the source files in the order above on a transparent
308 × 44 canvas in Chromium using light mode, high quality image smoothing
and a 44px square per icon. Export as WebP with quality 0.80. Both Hermes
transports use the same mark. Generic endpoints have no vendor attribution.
