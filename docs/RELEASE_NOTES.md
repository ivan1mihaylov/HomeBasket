Nothing about how the integration works changes in this one.

- **Marketplace category.** The manifest names the integration's category,
  shopping and groceries, so the Home Assistant Marketplace can file it there.
- **Install from the Marketplace.** Since Home Assistant 2026.11, HACS is part
  of Home Assistant as the Marketplace; the README shows both ways. Home
  Assistant 2026.12.2 or later is recommended: earlier versions use a JSON
  library with critical security flaws.
- **Tests on every push.** The tests now run in the Validate checks next to
  HACS and hassfest.
