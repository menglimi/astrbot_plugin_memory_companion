# Third-Party Notices

This repository (`astrbot_plugin_memory_companion`) is an original MIT-licensed codebase.
Certain client-side visual layout and label-culling algorithms in the Memory Atlas UI are
clean-room original implementations inspired by established open-source patterns from the
following permissively licensed projects:

---

## Sigma.js (MIT License)

- **Project**: Sigma.js (`https://github.com/jacomyal/sigma.js`)
- **License**: MIT License
- **Attribution**: Priority-ordered O(1) screen-space spatial-grid label collision culling
  (`ScreenLabelGrid` in `pages/记忆面板/atlas-3d-hud.js`) is a clean-room implementation
  inspired by Sigma.js's screen-space label grid rendering strategy.

## d3-force (ISC License)

- **Project**: d3-force (`https://github.com/d3/d3-force`)
- **License**: ISC License
- **Attribution**: Alpha-decay / velocity-decay cooling to exact rest (`alpha`, `alphaDecay`,
  `alphaMin`, `velocityDecay` in `pages/记忆面板/atlas-3d-geometry.js` and graph-mode camera
  damping in `pages/记忆面板/atlas-3d.js`) is a clean-room implementation inspired by
  d3-force's simulation cooling model.

---

For additional bundled UI asset notices, see `pages/记忆面板/licenses/`.
