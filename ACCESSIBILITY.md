# Accessibility

SuggestArr should be usable by as many people as possible, including people who
use a keyboard only, a screen reader, zoom, or high-contrast settings. We aim for
conformance with [WCAG 2.2](https://www.w3.org/TR/WCAG22/) level AA.

## Current status

SuggestArr has **not been formally audited** against WCAG, so we do not claim
conformance. What exists today:

- Light, dark and system themes
- Labels and ARIA attributes on interactive elements, and keyboard shortcuts on
  the approval queue
- A responsive layout that works on phones, tablets and desktops, and can be
  installed as an app

Known gaps are tracked as GitHub issues.

## What we do

- New interface work is checked for keyboard access, visible focus, colour
  contrast, text alternatives and screen reader labels before it is merged
- Accessibility problems are treated as bugs, not as feature requests

## Report a problem

If something is hard or impossible to use, please
[open an issue](https://github.com/giuseppe99barchetta/SuggestArr/issues/new/choose)
and include the page, the browser, any assistive technology you use, and what you
expected to happen. Pull requests that improve accessibility are very welcome;
see [CONTRIBUTING.md](CONTRIBUTING.md).
