---
name: sunset-ui
description: Build screens with Sunset UI, the company's component library. Load for any UI, page, form, layout, component or styling work in a front end.
---
# Sunset UI - PLACEHOLDER, replace with the real docs

The official docs (https://sunset-ui.therixai.com/docs/getting-started) sit behind a Potato login and have NOT been captured yet. Until this file is replaced with the real content, work like this and do not invent component names or props:

1. Find out whether the repo already uses it: `grep` package.json for "sunset"; look at how existing screens import components.
2. If the package is installed, read its real API from `node_modules/<package>` (README, `.d.ts` types, exports) before using any component.
3. Prefer Sunset UI components over hand-rolled HTML/CSS; follow the repo's existing screens for layout, spacing and theming patterns.
4. Screens must work on phone and desktop widths, be keyboard-accessible, and have readable contrast.
5. If you cannot confirm a component exists, say so in your finish message instead of guessing.

TODO (human): paste the install command, framework requirements, setup (providers, CSS imports, theme), component list and conventions from the docs here.
