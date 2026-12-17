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

## concaveman (ISC License)

- **Project**: concaveman (`https://github.com/mapbox/concaveman`)
- **License**: ISC License
- **Attribution**: Iterative edge-splitting concave hull refinement (`computeConcaveHull2D`
  in `pages/记忆面板/atlas-hulls-export.js`) is a clean-room implementation inspired by the
  Park-Oh / concaveman concave hull refinement algorithm.

## d3-delaunay (ISC License)

- **Project**: d3-delaunay (`https://github.com/d3/d3-delaunay`)
- **License**: ISC License
- **Attribution**: Radius-bounded Voronoi nearest-site magnetic star picking
  (`SpatialGrid.pickNearest` in `pages/记忆面板/atlas-view.js`) is a clean-room
  implementation inspired by Voronoi proximity picking in interactive scatter plots.

## @cosmos.gl/graph (MIT License)

- **Project**: @cosmos.gl/graph (`https://github.com/cosmosgl/graph`)
- **License**: MIT License
- **Attribution**: GPU-uniform timeline histogram bidirectional range cross-filtering
  (`aggregateTimelineDensityBuckets`, `computeTimelineRangeTopicStats`, and zero-reupload
  brush scrubbing in `pages/记忆面板/atlas-view.js`) is a clean-room implementation inspired
  by GPU-accelerated interactive histogram cross-filtering in `@cosmos.gl/graph`.

---

## Conceptual & Algorithmic References (Independent MIT Clean-Room Implementations)

The retrieval, graph diffusion, and score calibration modules in this repository are 100%
original MIT clean-room code tailored natively to `astrbot_plugin_memory_companion`'s
relational SQLite schema and `ScopeEnvelope` privacy model. No source code, prompts, or
licensed assets from GPL/AGPL projects are copied or redistributed.

- **Personalized PageRank (PPR) & Multi-Hop Associative Diffusion** (`core/graph_ppr.py`):
  Inspired by classic Personalized PageRank (Page et al., 1999; Haveliwala, 2002) and
  contemporary graph-augmented conversational memory architectures (such as HippoRAG and
  open-source companion memory designs including `Mai-with-u/MaiBot` / `A_memorix` at the
  high-level conceptual level of multi-hop PPR + posterior coverage-gap filling).
- **Scale-Invariant MAD Robust Standardization & Weighted Reciprocal Rank Fusion**
  (`core/score_fusion.py`): Based on standard Median Absolute Deviation (`1.4826 * MAD`)
  robust statistics and Reciprocal Rank Fusion (Cormack, Clarke & Buettcher, SIGIR 2009).
- **Programmatic Group Participant Anchors** (`core/summarizer.py`): Deterministic `[P1]` /
  `[P2]` / `[BOT]` session-local speaker tagging to eliminate same-nickname attribution
  ambiguity in multi-party chat summarization.
- **Cross-Domain Similarity Local Scaling (CSLS)** (`core/csls_index.py`): Standard public
  hubness-debiasing formulation `2 * cos(q, x) - r_T(x)` (Conneau et al., ICLR 2018) with
  lazy per-scope k-NN local density caching (`k=10`) keyed by `vector_revision`.
- **Position-Independent Multi-Turn Associative Max-Pooling & Independent Graph Entity Vector
  Pool** (`core/multi_turn_window.py`, `core/entity_vector_pool.py`): Independent MIT
  clean-room implementations of zero-LLM multi-turn window association and scoped
  entity/relation embedding pools for relational query graph-channel reweighting.
- **First-Person Direct-Quote Verification & Bi-Temporal Fuzzy Correction Cascade**
  (`core/first_person_verifier.py`, `core/correction_cascade.py`): 100% original MIT
  clean-room prompt contracts and bi-temporal preview/apply self-healing pipeline.

## Perceptual Hashing & Offline Evaluation References (MIT Clean-Room)

- **64-bit Difference Perceptual Hashing (dHash)** (`core/image_memory.py`): Independent MIT
  clean-room implementation of the classic 9x8 grayscale horizontal-gradient dHash technique
  (Neal Krawetz, 2013) tailored natively to `memory_image_assets` and `ScopeEnvelope` privacy
  isolation, conceptually inspired by perceptual image deduplication in conversational
  companion systems.
- **Offline Retrieval Evaluation & Coordinate Auto-Tuning** (`scripts/tune_retrieval.py`):
  Independent MIT clean-room evaluation harness measuring `Recall@5`, `MRR`, and `p95_ms`
  with rollback snapshots.

---

For additional bundled UI asset notices, see `pages/记忆面板/licenses/`.
