# DWG font rendering

## First slice

Full Studio uses this display adapter only behind its existing drawing fidelity gate. Lite, editable entities, geometry, selection and commit state are unchanged. Engine supplements copy text_styles as private metadata under the existing identity and clean session checks. Engine text geometry remains engine owned.

The intake catalogue is an object keyed by style name. A supported example is the following.

```json
{"office":{"name":"Office","font":"Arial.ttf","width":1.0,"oblique":0.0}}
```

Parser style numbers can also be strings. Lookup ignores case in catalogue keys and record names. Labels retain style, width_factor, oblique, halign and valign through block expansion and screen projection. Display properties supply insertion_point, alignment_point and normal without changing entity rows. Attached attributes use their existing parent coordinate convention.

The allowlist maps Arial, Times New Roman, Courier New and Calibri basenames to literal browser families. It accepts the regular names and known TTF suffixes for bold, italic and bold italic. Paths, arbitrary family names, SHX names and inline font instructions never become CSS. No font files, assets, registrations or fetches are introduced.

Resolution is synchronous and cached per overlay. At 32 pixels the monospace and serif reference advances must differ by more than 0.01 pixels. With the requested local family first, both fallback chains must agree within 0.01 pixels. A registered web face with the same family is rejected to avoid asynchronous loading. A successful probe establishes stable local metrics. Font identity and glyph coverage remain unverified. Browsers can substitute or synthesize faces. Recreate the overlay to reconsider installed fonts.

Missing, unmapped, SHX and rejected registered faces use the existing ui-monospace, SFMono-Regular, Menlo, monospace stack. Returned painted items expose fontFamily and fontFallback. The reasons are local-metrics, missing-local, unmapped, shx and registered-face. Fallback uses normal weight and slant, keeps the anchor and applies the same width and oblique transforms. No custom font is guessed. Metric equivalence still needs a CAD reference.

Entity width and oblique override style defaults, including explicit zero oblique. Width must be finite, positive and at most 100. Oblique must be finite and within 85 degrees of zero. Invalid values fall back to valid style values, then width 1 and oblique 0. A missing entity height uses positive style height up to 100, otherwise 2.5 drawing units. Existing projection culling, 48 pixel font cap and 2000 visible label limit remain.

TEXT and attributes support left, center, right, baseline, bottom, middle and top alignment. Horizontal mode 4 uses center and middle. Available OCS anchors are converted before block transforms. Fit mode 5 scales the measured advance to the two anchors. Aligned mode 3 also scales height. The additional fit multiplier is limited to 100. Missing or degenerate anchor pairs use ordinary anchoring without fitting. MTEXT retains its existing nine attachment positions, line spacing and masks.

## Precise limits

Canvas em size and baseline metrics are approximations of CAD cap height and alignment. Browser font substitution, per glyph fallback and synthetic bold or italic prevent exact fidelity claims. No SHX strokes, BigFont decoding, vertical style flags, generation flags, MTEXT rich runs, wrapping or shaping controls are implemented. Nonuniform and mirrored block text still inherits the existing approximate height and rotation treatment.

The parser retains referenced Standard and attribute styles, explicit text heights and both anchors in display metadata when handles are available. Missing or duplicate handles and exhausted metadata budgets can leave labels without style information. With older intakes, an explicit 2.5 unit height can be indistinguishable from an omitted height.

## Next slices

1. Extend style coverage for missing handles and preserve generation flags, encoding and BigFont references in display metadata. Keep writer schemas and edit state independent. Report missing metadata and unsupported cases by handle.
2. Define a licensed font manifest with content hashes, face identity, version, provenance and embedding permissions. Require explicit user supplied files or approved redistributable fonts. Never search arbitrary drawing paths or silently download substitutes. Review redistribution and derivative outline rights before shipping assets.
3. Implement a genuine SHX interpreter in an isolated worker. Begin with documented shape opcodes and explicit unsupported opcode errors. Bound each file to 8 MiB, each glyph to 10000 instructions and 20000 segments, recursion to 16 and each drawing to one million emitted segments. Detect cycles, invalid offsets and exhausted budgets. Cache strokes and advances by font hash and glyph identifier. Reject unsupported dialects with counted fallback.
4. Add BigFont only after encoding and lead byte range validation. Pair the declared primary SHX and BigFont explicitly. Bound lookup tables and decoded text, preserve advance and pen movement rules, and verify mixed single byte and double byte strings against licensed references. Do not infer encoding from appearance.
5. Add deterministic TrueType outlines and metrics from approved local bytes. Validate table offsets, cmap coverage, units per em, advances, kerning, composite depth and shaping requirements. Bound file size, glyph count and outline complexity before allocation. Resolve fallback per missing glyph explicitly and expose coverage counts before drawing.
6. Verify licensed golden drawings against a trusted CAD renderer on pinned fonts and viewport settings. Include TEXT alignment modes, rotated and oblique text, width overrides, nested blocks, attributes, MTEXT attachments, SHX symbols and mixed BigFont text. Measure anchor error, advance error, glyph bounds and image differences at multiple zooms. Target anchor error at most 0.5 CSS pixels and advance error at most 1 percent for supported cases. Track fallback and uncovered glyph counts separately. Do not label the first slice exact until these checks pass.

## Verification

Use ephemeral in-memory DXF and JavaScript cases with PYTHONPATH=server and disabled Python bytecode output. Check numeric string defaults, case variants, rejected paths and families, present and absent local metrics, transforms, block and attribute propagation, MTEXT attachment and source immutability. No persistent tests or fixtures are required. Compare headless browser output with the G05 reference when licensed fonts and CAD plots are available.
